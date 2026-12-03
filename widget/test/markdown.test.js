import test from 'node:test';
import assert from 'node:assert/strict';
import { parseMarkdown, renderMarkdown, markdownToPlainText, MAX_MARKDOWN_LENGTH } from '../markdown.js';
import { safeHttpUrl } from '../urls.js';

// Minimal DOM double: just enough to see what the renderer builds. It has no
// innerHTML, so any use of it by the renderer would throw or leave no trace.
class FakeNode {
  constructor(name, text = '') {
    this.name = name;
    this.text = text;
    this.attrs = {};
    this.children = [];
  }
  setAttribute(k, v) {
    this.attrs[k] = String(v);
  }
  appendChild(c) {
    this.children.push(c);
    return c;
  }
  set textContent(v) {
    this.children = [new FakeNode('#text', String(v))];
  }
  set innerHTML(_v) {
    throw new Error('innerHTML must never be used for model text');
  }
}
const fakeDoc = {
  createElement: (n) => new FakeNode(n),
  createTextNode: (t) => new FakeNode('#text', t),
  createDocumentFragment: () => new FakeNode('#fragment'),
};

function walk(node, visit) {
  visit(node);
  node.children.forEach((c) => walk(c, visit));
}
const elements = (frag) => {
  const out = [];
  walk(frag, (n) => n.name !== '#text' && n.name !== '#fragment' && out.push(n));
  return out;
};
const textOf = (frag) => {
  let s = '';
  walk(frag, (n) => {
    if (n.name === '#text') s += n.text;
  });
  return s;
};

const GOOD = 'https://www.example.com/en/tickets/change';
const ctx = (extra = {}) => ({ allowedUrls: new Set([GOOD]), ...extra });
const render = (md, c = ctx()) => renderMarkdown(parseMarkdown(md, c), fakeDoc);

test('renders paragraphs, emphasis, inline code and lists', () => {
  const frag = render('Hello **bold** and *it* and `code`.\n\nSecond.\n\n- one\n- two\n\n1. a\n2. b');
  const names = elements(frag).map((e) => e.name);
  assert.deepEqual(names, ['p', 'strong', 'em', 'code', 'p', 'ul', 'li', 'li', 'ol', 'li', 'li']);
  assert.equal(textOf(frag), 'Hello bold and it and code.Second.onetwoab');
});

test('a link is kept only when its URL exactly matches a result URL', () => {
  const frag = render(`[change](${GOOD}) and [other](https://www.example.com/en/tickets/change/)`);
  const links = elements(frag).filter((e) => e.name === 'a');
  assert.equal(links.length, 1);
  assert.equal(links[0].attrs.href, GOOD);
  assert.match(links[0].attrs.rel, /noopener/);
  // The refused link is plain text: its label survives, its URL does not.
  assert.equal(textOf(frag), 'change and other');
});

test('refuses javascript:, data: and vbscript: URLs even if they were in the allowed set', () => {
  const bad = ['javascript:alert(1)', 'data:text/html,<script>alert(1)</script>', 'vbscript:x', 'JaVaScRiPt:alert(1)'];
  const c = ctx({ allowedUrls: new Set([...bad, GOOD]) });
  for (const url of bad) {
    const frag = render(`[x](${url})`, c);
    assert.equal(elements(frag).filter((e) => e.name === 'a').length, 0, url);
    assert.equal(textOf(frag), 'x');
  }
});

test('raw HTML is literal text, never elements', () => {
  const frag = render('<img src=x onerror=alert(1)> <script>alert(2)</script> <b>hi</b>\n\n- <a href="https://evil.example">x</a>');
  const names = elements(frag).map((e) => e.name);
  assert.ok(names.length > 0 && names.every((n) => ['p', 'ul', 'li'].includes(n)), names.join());
  assert.match(textOf(frag), /<img src=x onerror=alert\(1\)> <script>alert\(2\)<\/script> <b>hi<\/b>/);
});

test('images are never rendered, even with an allowed URL; the alt text is kept', () => {
  const frag = render(`![logo](${GOOD}) and ![t](https://evil.example/p.png)`);
  assert.equal(elements(frag).filter((e) => ['img', 'a'].includes(e.name)).length, 0);
  assert.equal(textOf(frag), 'logo and t');
});

test('citation markers become links only when a citation resolves them to a result URL', () => {
  const citations = new Map([
    [1, { url: GOOD, title: 'Change a ticket' }],
    [2, { url: 'javascript:alert(1)', title: 'bad' }],
  ]);
  const frag = render('Yes [1], no [2], unknown [3], not a marker [x].', ctx({ citations }));
  const links = elements(frag).filter((e) => e.name === 'a');
  assert.equal(links.length, 1);
  assert.equal(links[0].attrs.href, GOOD);
  assert.equal(links[0].attrs['data-marker'], '1');
  assert.equal(links[0].attrs.title, 'Change a ticket');
  assert.equal(textOf(frag), 'Yes [1], no [2], unknown [3], not a marker [x].');
});

test('a link inside link text cannot nest or smuggle a second URL', () => {
  const frag = render(`[[a](${GOOD})](${GOOD})`);
  assert.ok(elements(frag).filter((e) => e.name === 'a').length <= 1);
});

test('partial markup while streaming degrades to text instead of throwing', () => {
  for (const partial of ['**bold', '*it', '`code', '[lab', '[lab](https://x', '[1', '- ', '![a', '']) {
    assert.doesNotThrow(() => render(partial), partial);
  }
  assert.equal(textOf(render('see **bol')), 'see **bol');
});

test('snake_case words are not italicised', () => {
  const frag = render('use my_var_name here');
  assert.equal(elements(frag).filter((e) => e.name === 'em').length, 0);
});

test('input is truncated to the size cap', () => {
  const frag = render('a'.repeat(MAX_MARKDOWN_LENGTH + 5000));
  assert.equal(textOf(frag).length, MAX_MARKDOWN_LENGTH);
});

test('renderer never calls innerHTML (the fake throws if it does)', () => {
  assert.doesNotThrow(() => render('**x** `y` [z](' + GOOD + ') <b>q</b>'));
});

test('safeHttpUrl accepts http(s) only and never rewrites the string', () => {
  assert.equal(safeHttpUrl(GOOD), GOOD);
  assert.equal(safeHttpUrl('http://a.example/x'), 'http://a.example/x');
  for (const bad of ['javascript:alert(1)', '/relative', '//host/x', 'ftp://a.example', 'https://a.example/ x', 'https://a.example/\n', '', null, 42]) {
    assert.equal(safeHttpUrl(bad), null, String(bad));
  }
});

test('markdownToPlainText strips markup for the screen-reader announcer', () => {
  assert.equal(markdownToPlainText('- a **b** [c](https://x.example) `d`\n- e'), 'a b c d e');
});
