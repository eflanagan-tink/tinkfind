// <ai-search>: search box, results list and streamed, cited answer.
// Framework-agnostic custom element in Shadow DOM. See widget/README.md.
//
//   <script type="module" src="/path/to/ai-search.js"></script>
//   <ai-search endpoint="/ai-search/v1"></ai-search>

import { DEFAULT_LOCALE, normaliseLocale, t, tPlural } from './i18n.js';
import { allowedUrlSet, createSentenceChunker, organise } from './answer.js';
import { markdownToPlainText, parseMarkdown, renderMarkdown } from './markdown.js';
import { createSession } from './session.js';
import { CSS } from './styles.js';

const ANNOUNCE_INTERVAL_MS = 2500; // screen readers hear new sentences at most this often
const RENDER_INTERVAL_MS = 80; // visual stream refresh
const ANNOUNCER_CLEAR_MS = 6000;
const OFF_VALUES = new Set(['off', 'false', '0', 'no']);

let sheet;
function applyStyles(root) {
  try {
    // A constructed stylesheet is not blocked by a CSP that forbids inline <style>.
    sheet ??= new CSSStyleSheet();
    if (!sheet.cssRules.length) sheet.replaceSync(CSS);
    root.adoptedStyleSheets = [sheet];
  } catch {
    const style = document.createElement('style');
    style.textContent = CSS;
    root.appendChild(style);
  }
}

function h(tag, props = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === false || v == null) continue;
    if (k === 'text') el.textContent = v;
    else el.setAttribute(k, v === true ? '' : String(v));
  }
  el.append(...children);
  return el;
}

function displayUrl(url) {
  try {
    const u = new URL(url);
    const path = u.pathname === '/' ? '' : u.pathname;
    return `${u.hostname}${path}`;
  } catch {
    return '';
  }
}

let counter = 0;

export class AiSearch extends HTMLElement {
  static observedAttributes = ['endpoint', 'public-key', 'locale', 'answers', 'placeholder', 'heading-level'];

  #id = `ai-search-${++counter}`;
  #fetch = null;
  #session = null;
  #els = null;
  #renderTimer = 0;
  #announceTimer = 0;
  #clearTimer = 0;
  #chunker = createSentenceChunker();
  #lastView = '';
  #announceId = 0;

  /** Inject a fetch implementation (tests, demos). Defaults to the global fetch. */
  set fetchImpl(fn) {
    this.#fetch = typeof fn === 'function' ? fn : null;
  }
  get fetchImpl() {
    return this.#fetch;
  }

  get locale() {
    return normaliseLocale(this.getAttribute('locale') || document.documentElement.lang || DEFAULT_LOCALE);
  }
  get answersEnabled() {
    const v = this.getAttribute('answers');
    return v === null ? true : !OFF_VALUES.has(v.trim().toLowerCase());
  }
  get #level() {
    const n = Number.parseInt(this.getAttribute('heading-level') ?? '2', 10);
    return n >= 1 && n <= 5 ? n : 2;
  }

  /** The text in the search box. */
  get value() {
    return this.#els?.input.value ?? '';
  }
  set value(v) {
    if (this.#els) this.#els.input.value = String(v ?? '');
  }

  /** Run a query programmatically (also fills the search box). */
  search(query) {
    this.#build();
    this.value = query;
    return this.#session.search(query);
  }

  cancel() {
    this.#session?.cancel();
  }

  focus(options) {
    this.#els?.input.focus(options);
  }

  connectedCallback() {
    this.#build();
    if (!this.getAttribute('endpoint')) {
      console.error('<ai-search>: the "endpoint" attribute is required (base URL of the search proxy routes).');
    }
  }

  disconnectedCallback() {
    this.#session?.cancel();
    this.#stopAnnouncer();
    clearTimeout(this.#renderTimer);
    this.#renderTimer = 0;
  }

  attributeChangedCallback(name) {
    if (!this.#els) return;
    if (name === 'locale' || name === 'placeholder' || name === 'heading-level') this.#renderNow(true);
  }

  #build() {
    if (this.#els) return;
    const root = this.attachShadow({ mode: 'open' });
    applyStyles(root);

    const input = h('input', {
      id: `${this.#id}-q`,
      type: 'search',
      name: 'q',
      maxlength: 500,
      autocomplete: 'off',
      enterkeyhint: 'search',
    });
    const label = h('label', { class: 'sr-only', for: input.id });
    const submit = h('button', { type: 'submit' });
    const form = h('form', { role: 'search' }, label, input, submit);

    const announcer = h('p', { class: 'sr-only', 'aria-live': 'polite', 'aria-atomic': 'false' });

    const resultsHeading = h('div', { class: 'heading', role: 'heading', id: `${this.#id}-rh` });
    const count = h('p', { class: 'count', role: 'status' });
    const resultsError = h('p', { class: 'error', role: 'alert' });
    const list = h('div', { class: 'results' });
    const more = h('button', { type: 'button', class: 'secondary more' });
    const results = h('section', { 'aria-labelledby': resultsHeading.id }, resultsHeading, count, resultsError, list, more);

    const answerHeading = h('div', { class: 'heading', role: 'heading', id: `${this.#id}-ah` });
    const notice = h('p', { class: 'notice' });
    const generating = h('p', { class: 'status streaming' });
    const warning = h('p', { class: 'warning' });
    const answerError = h('p', { class: 'error', role: 'alert' });
    const body = h('div', { class: 'answer-body' });
    const sources = h('ul', { class: 'sources' });
    const answer = h('section', { class: 'answer', 'aria-labelledby': answerHeading.id },
      answerHeading, notice, generating, warning, answerError, body, sources);

    const container = h('div', { class: 'root' }, form, announcer, answer, results);
    root.appendChild(container);

    this.#els = {
      container, input, label, submit, announcer, results, resultsHeading, count, resultsError, list, more,
      answer, answerHeading, notice, generating, warning, answerError, body, sources,
    };

    form.addEventListener('submit', (e) => {
      e.preventDefault();
      this.#session.search(input.value);
    });
    more.addEventListener('click', () => this.#session.loadMore());
    container.addEventListener('click', (e) => this.#onLinkClick(e));

    this.#session = createSession(
      () => ({
        fetch: this.#fetch ?? undefined,
        endpoint: this.getAttribute('endpoint') ?? '',
        publicKey: this.getAttribute('public-key') || undefined,
        locale: this.locale,
        answers: this.answersEnabled,
      }),
      {
        onChange: (state) => this.#onChange(state),
        onEvent: (name, detail) =>
          this.dispatchEvent(new CustomEvent(`ai-search:${name}`, { detail, bubbles: true, composed: true })),
      },
    );
    this.#renderNow(true);
  }

  #onLinkClick(e) {
    const a = e.target instanceof Element ? e.target.closest('a[href]') : null;
    if (!a) return;
    const event = new CustomEvent('ai-search:result-click', {
      detail: {
        url: a.getAttribute('href'),
        title: a.getAttribute('data-title') || a.getAttribute('title') || a.textContent,
        id: a.getAttribute('data-id') || '',
        position: Number(a.getAttribute('data-position')) || null,
        source: a.getAttribute('data-source') || 'result', // result | citation | answer-link
        query: this.#session.state.query,
      },
      bubbles: true,
      composed: true,
      cancelable: true, // a host router may preventDefault() and navigate itself
    });
    if (!this.dispatchEvent(event)) e.preventDefault();
  }

  // ---- rendering -----------------------------------------------------------

  #onChange(state) {
    const view = `${state.status}|${state.answer.phase}|${state.answer.degraded}|${state.loadingMore}`;
    const phaseChanged = view !== this.#lastView;
    this.#lastView = view;
    this.#syncAnnouncer(state);
    if (phaseChanged) this.#renderNow();
    else if (!this.#renderTimer) this.#renderTimer = setTimeout(() => this.#renderNow(), RENDER_INTERVAL_MS);
  }

  #renderNow(texts = false) {
    clearTimeout(this.#renderTimer);
    this.#renderTimer = 0;
    const e = this.#els;
    const s = this.#session.state;
    const lang = this.locale;
    const level = this.#level;

    e.container.setAttribute('lang', lang);
    if (texts || !e.label.textContent) {
      e.label.textContent = t(lang, 'search.label');
      e.submit.textContent = t(lang, 'search.submit');
    }
    e.input.setAttribute('placeholder', this.getAttribute('placeholder') ?? t(lang, 'search.placeholder'));
    for (const el of [e.resultsHeading, e.answerHeading]) el.setAttribute('aria-level', String(level));
    e.resultsHeading.textContent = t(lang, 'results.heading');
    e.answerHeading.textContent = t(lang, 'answer.heading');
    e.notice.textContent = t(lang, 'answer.notice');

    this.#renderResults(s, lang, level);
    this.#renderAnswer(s, lang);
  }

  #problemText(lang, scope, problem) {
    const key = `${scope}.error`;
    const base = t(lang, `${key}.${problem.status}`) !== `${key}.${problem.status}`
      ? t(lang, `${key}.${problem.status}`)
      : t(lang, key);
    return problem.requestId ? `${base} ${t(lang, 'error.reference', { id: problem.requestId })}` : base;
  }

  #renderResults(s, lang, level) {
    const e = this.#els;
    const active = s.status !== 'idle';
    e.results.hidden = !active;
    e.results.setAttribute('aria-busy', String(s.status === 'loading' || s.loadingMore));
    if (!active) return;

    if (s.status === 'loading') e.count.textContent = t(lang, 'results.loading');
    else if (s.status === 'ready') e.count.textContent = tPlural(lang, 'results.count', s.hits.length, { query: s.query });
    else e.count.textContent = '';

    const failed = s.status === 'error' || (s.status === 'ready' && s.searchError);
    e.resultsError.hidden = !failed;
    if (failed) {
      e.resultsError.textContent =
        s.status === 'error' ? this.#problemText(lang, 'results', s.searchError) : t(lang, 'results.moreError');
    }

    e.list.replaceChildren();
    const grouped = s.answer.phase === 'done' && s.answer.groups.length > 0;
    let position = 0;
    const appendHits = (parent, hits) => {
      const ul = h('ul', { class: 'results' });
      for (const hit of hits) ul.appendChild(this.#resultItem(hit, ++position));
      parent.appendChild(ul);
    };
    if (grouped) {
      const { groups, rest } = organise(s.hits, s.answer.groups);
      for (const g of groups) {
        e.list.appendChild(h('div', { class: 'group-title', role: 'heading', 'aria-level': level + 1, text: g.title }));
        appendHits(e.list, g.hits);
      }
      if (rest.length) {
        e.list.appendChild(h('div', { class: 'group-title', role: 'heading', 'aria-level': level + 1, text: t(lang, 'results.rest') }));
        appendHits(e.list, rest);
      }
    } else {
      appendHits(e.list, s.hits);
    }

    e.more.hidden = !(s.nextCursor && s.hitsFrom === 'search');
    e.more.disabled = s.loadingMore;
    e.more.textContent = t(lang, s.loadingMore ? 'results.moreLoading' : 'results.more');
  }

  #resultItem(hit, position) {
    const li = h('li', { class: 'result' });
    if (hit.locale) li.setAttribute('lang', hit.locale);
    li.append(
      h('a', {
        class: 'title',
        href: hit.url, // already validated as http(s) by parseHit
        rel: 'noopener noreferrer',
        'data-source': 'result',
        'data-id': hit.id,
        'data-position': position,
        'data-title': hit.title,
        text: hit.title,
      }),
      h('p', { class: 'url', text: displayUrl(hit.url) }),
    );
    if (hit.snippet) li.appendChild(h('p', { class: 'snippet', text: hit.snippet }));
    return li;
  }

  #renderAnswer(s, lang) {
    const e = this.#els;
    const a = s.answer;
    // Nothing to summarise when the search found nothing: no panel, no "no summary" note.
    const nothingFound = s.status === 'ready' && s.hits.length === 0 && (a.phase === 'done' || a.phase === 'degraded');
    const active = s.answersEnabled && s.status !== 'idle' && !nothingFound;
    e.answer.hidden = !active;
    if (!active) return;

    const streaming = a.phase === 'streaming';
    e.answer.setAttribute('aria-busy', String(streaming && !a.degraded));
    e.notice.hidden = a.degraded || a.phase === 'error';

    e.generating.hidden = !(streaming && !a.degraded);
    e.generating.textContent = t(lang, 'answer.generating');

    e.warning.hidden = !a.degraded;
    e.warning.textContent = t(lang, 'answer.degraded');

    e.answerError.hidden = a.phase !== 'error';
    if (a.phase === 'error') e.answerError.textContent = this.#problemText(lang, 'answer', a.error);

    // While streaming, the visual text is hidden from assistive tech: the
    // throttled live region announces whole sentences instead (see #syncAnnouncer).
    // Once the answer is final the visual text is exposed and the live region emptied.
    if (streaming) e.body.setAttribute('aria-hidden', 'true');
    else e.body.removeAttribute('aria-hidden');

    const ctx = {
      allowedUrls: allowedUrlSet(s.hits, a.hits, [...a.citations.values()]),
      citations: a.citations,
    };
    e.body.replaceChildren(renderMarkdown(parseMarkdown(a.summary, ctx), document));
    for (const link of e.body.querySelectorAll('a[data-marker]')) {
      link.setAttribute('aria-label', t(lang, 'answer.source', { marker: link.dataset.marker, title: link.title }));
    }

    e.sources.replaceChildren();
    if (a.phase === 'done') {
      for (const [marker, cite] of [...a.citations].sort((x, y) => x[0] - y[0])) {
        e.sources.appendChild(
          h('li', {}, h('a', {
            href: cite.url,
            rel: 'noopener noreferrer',
            'data-source': 'citation',
            'data-id': cite.id,
            'data-title': cite.title,
            text: `[${marker}] ${cite.title}`,
          })),
        );
      }
    }
    e.sources.hidden = e.sources.childElementCount === 0;
  }

  // ---- screen-reader announcements for the streamed answer ------------------

  #syncAnnouncer(state) {
    const phase = state.answer.phase;
    const lang = this.locale;
    const e = this.#els;
    if (phase === 'streaming' && state.status !== 'idle' && !state.answer.degraded) {
      if (this.#announceId !== state.searchId) {
        // A new query: start a fresh announcement run.
        this.#announceId = state.searchId;
        this.#stopAnnouncer();
        clearTimeout(this.#clearTimer);
        this.#chunker.reset();
        e.announcer.replaceChildren();
      }
      if (!this.#announceTimer) {
        this.#announceTimer = setInterval(() => this.#announce(false), ANNOUNCE_INTERVAL_MS);
      }
      return;
    }
    if (this.#announceTimer) {
      this.#stopAnnouncer();
      if (phase === 'done') {
        this.#announce(true);
        e.announcer.appendChild(h('span', { text: ` ${t(lang, 'answer.ready')}` }));
      }
      this.#clearTimer = setTimeout(() => e.announcer.replaceChildren(), ANNOUNCER_CLEAR_MS);
    }
  }

  #announce(final) {
    const summary = this.#session.state.answer.summary;
    const text = markdownToPlainText(this.#chunker.next(summary, final));
    if (text) this.#els.announcer.appendChild(h('span', { text: ` ${text}` }));
  }

  #stopAnnouncer() {
    clearInterval(this.#announceTimer);
    this.#announceTimer = 0;
  }
}

if (!customElements.get('ai-search')) customElements.define('ai-search', AiSearch);
