// Restricted markdown for LLM summaries (OWASP LLM05: model output is untrusted).
//
// Two steps so the security decisions are testable without a DOM:
//   1. parseMarkdown(text, ctx) -> a small AST. Every link decision is made here:
//      a link survives only if its URL is exactly one the API delivered
//      (ctx.allowedUrls) and is plain http(s). Anything else becomes plain text.
//   2. renderMarkdown(ast, doc) -> DOM nodes built with createElement /
//      createTextNode only. Model text never goes through innerHTML.
//
// Supported: paragraphs, **bold**, *italic* / _italic_, `inline code`,
// "-", "*", "+" and "1." lists, [text](url) links, [n] citation markers.
// Not supported, by design: raw HTML (shown as literal text), images (the alt
// text is shown), headings (shown as text), tables, blockquotes, code blocks.

import { safeHttpUrl } from './urls.js';

export const MAX_MARKDOWN_LENGTH = 20000;

const LINK_RE = /\[([^\[\]]*)\]\(((?:[^\s()]|\([^\s()]*\))+)(?:\s+"[^"]*")?\)/y;
const MARKER_RE = /\[(\d{1,3})\]/y;
const LIST_ITEM_RE = /^\s{0,3}([-*+]|\d{1,3}[.)])\s+(.*)$/;

function isAllowed(url, ctx) {
  return ctx.allowedUrls.has(url) && safeHttpUrl(url) !== null;
}

function matchAt(re, text, index) {
  re.lastIndex = index;
  return re.exec(text);
}

function parseInline(text, ctx, inLink = false) {
  const out = [];
  let buf = '';
  const flush = () => {
    if (buf) out.push({ type: 'text', text: buf });
    buf = '';
  };
  let i = 0;
  while (i < text.length) {
    const c = text[i];

    if (c === '`') {
      const j = text.indexOf('`', i + 1);
      if (j > i + 1) {
        flush();
        out.push({ type: 'code', text: text.slice(i + 1, j) });
        i = j + 1;
        continue;
      }
    }

    if (c === '*' && text[i + 1] === '*') {
      const j = text.indexOf('**', i + 2);
      if (j > i + 2) {
        flush();
        out.push({ type: 'strong', children: parseInline(text.slice(i + 2, j), ctx, inLink) });
        i = j + 2;
        continue;
      }
    }

    if (c === '*' || (c === '_' && !/[\p{L}\p{N}]/u.test(text[i - 1] ?? ''))) {
      const j = text.indexOf(c, i + 1);
      if (j > i + 1 && !/\s/.test(text[i + 1]) && !/\s/.test(text[j - 1])) {
        flush();
        out.push({ type: 'em', children: parseInline(text.slice(i + 1, j), ctx, inLink) });
        i = j + 1;
        continue;
      }
    }

    if (c === '!' && text[i + 1] === '[') {
      // Image syntax: never an image, never a link. Keep the alt text only.
      const m = matchAt(LINK_RE, text, i + 1);
      if (m) {
        flush();
        out.push(...parseInline(m[1], ctx, true));
        i += 1 + m[0].length;
        continue;
      }
    }

    if (c === '[') {
      const link = matchAt(LINK_RE, text, i);
      if (link) {
        flush();
        const children = parseInline(link[1], ctx, true);
        if (!inLink && isAllowed(link[2], ctx)) {
          out.push({ type: 'link', href: link[2], children, source: 'answer-link' });
        } else {
          out.push(...children); // not a result URL: plain text, the URL is dropped
        }
        i += link[0].length;
        continue;
      }
      const marker = matchAt(MARKER_RE, text, i);
      if (marker) {
        flush();
        const n = Number(marker[1]);
        const cite = ctx.citations?.get(n);
        if (!inLink && cite && isAllowed(cite.url, ctx)) {
          out.push({
            type: 'link',
            href: cite.url,
            title: cite.title,
            marker: n,
            children: [{ type: 'text', text: `[${n}]` }],
            source: 'citation',
          });
        } else {
          out.push({ type: 'text', text: marker[0] });
        }
        i += marker[0].length;
        continue;
      }
    }

    buf += c;
    i += 1;
  }
  flush();
  return out;
}

function parseBlocks(text, ctx) {
  const blocks = [];
  let cur = null; // the open block: paragraph or list
  let afterBlank = false;
  const paragraph = (line) => {
    cur = { type: 'p', lines: [line.trim()] };
    blocks.push(cur);
  };

  for (const raw of text.split(/\r\n|\n|\r/)) {
    if (raw.trim() === '') {
      afterBlank = true;
      if (cur?.type === 'p') cur = null;
      continue;
    }
    const item = LIST_ITEM_RE.exec(raw);
    if (item) {
      const ordered = /\d/.test(item[1]);
      if (cur?.type !== 'list' || cur.ordered !== ordered) {
        cur = { type: 'list', ordered, items: [] };
        blocks.push(cur);
      }
      cur.items.push([item[2].trim()]);
    } else if (cur && !afterBlank) {
      // Continuation line of the open paragraph or list item.
      if (cur.type === 'p') cur.lines.push(raw.trim());
      else cur.items[cur.items.length - 1].push(raw.trim());
    } else {
      paragraph(raw);
    }
    afterBlank = false;
  }

  return blocks.map((b) =>
    b.type === 'p'
      ? { type: 'p', children: parseInline(b.lines.join(' '), ctx) }
      : {
          type: 'list',
          ordered: b.ordered,
          items: b.items.map((lines) => parseInline(lines.join(' '), ctx)),
        },
  );
}

/**
 * @param {string} text untrusted markdown
 * @param {{allowedUrls: Set<string>, citations?: Map<number, {url: string, title?: string}>}} ctx
 */
export function parseMarkdown(text, ctx) {
  const safeCtx = { allowedUrls: ctx?.allowedUrls ?? new Set(), citations: ctx?.citations };
  const source = typeof text === 'string' ? text.slice(0, MAX_MARKDOWN_LENGTH) : '';
  return parseBlocks(source, safeCtx);
}

function renderInline(nodes, doc, parent) {
  for (const n of nodes) {
    switch (n.type) {
      case 'text':
        parent.appendChild(doc.createTextNode(n.text));
        break;
      case 'code': {
        const el = doc.createElement('code');
        el.textContent = n.text;
        parent.appendChild(el);
        break;
      }
      case 'strong':
      case 'em': {
        const el = doc.createElement(n.type === 'strong' ? 'strong' : 'em');
        renderInline(n.children, doc, el);
        parent.appendChild(el);
        break;
      }
      case 'link': {
        const el = doc.createElement('a');
        el.setAttribute('href', n.href);
        el.setAttribute('rel', 'noopener noreferrer');
        el.setAttribute('data-source', n.source);
        if (n.title) el.setAttribute('title', n.title);
        if (n.marker) el.setAttribute('data-marker', String(n.marker));
        renderInline(n.children, doc, el);
        parent.appendChild(el);
        break;
      }
      default:
        break;
    }
  }
}

/** Build DOM for an AST from parseMarkdown. Returns a DocumentFragment. */
export function renderMarkdown(blocks, doc) {
  const frag = doc.createDocumentFragment();
  for (const b of blocks) {
    if (b.type === 'p') {
      const p = doc.createElement('p');
      renderInline(b.children, doc, p);
      frag.appendChild(p);
    } else {
      const list = doc.createElement(b.ordered ? 'ol' : 'ul');
      for (const item of b.items) {
        const li = doc.createElement('li');
        renderInline(item, doc, li);
        list.appendChild(li);
      }
      frag.appendChild(list);
    }
  }
  return frag;
}

/** Plain text of a markdown source, for the screen-reader announcer. */
export function markdownToPlainText(text) {
  return String(text)
    .replace(/!?\[([^\[\]]*)\]\((?:[^\s()]|\([^\s()]*\))*\)/g, '$1')
    .replace(/^\s{0,3}(?:[-*+]|\d{1,3}[.)])\s+/gm, '')
    .replace(/[*_`]/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}
