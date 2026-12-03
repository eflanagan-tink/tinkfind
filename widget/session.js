// Search session: runs /search and /answer for the current query, cancels the
// previous query's requests when a new one starts, and keeps the state the UI
// renders. No DOM; `fetch` is injected, so it is testable with a fake.

import {
  initialAnswerState,
  interruptAnswer,
  parseHits,
  parseProblem,
  reduceAnswer,
  createRequestSlot,
} from './answer.js';
import { readSse } from './sse.js';

export const DEFAULT_LIMIT = 10;

export function buildRequest(endpoint, path, { query, locale, limit, cursor, publicKey, signal, stream }) {
  const headers = { 'Content-Type': 'application/json', Accept: stream ? 'text/event-stream' : 'application/json' };
  // Only plug-less sites send a key from the browser. Plugin routes add the
  // secret key server-side and the browser never holds one.
  if (publicKey) headers['X-Search-Key'] = publicKey;
  const body = { query, locale, limit };
  if (cursor) body.cursor = cursor;
  return [
    `${endpoint.replace(/\/+$/, '')}/${path}`,
    { method: 'POST', headers, body: JSON.stringify(body), signal },
  ];
}

export function initialSessionState() {
  return {
    searchId: 0, // increments per query, lets the UI tell a new query from an update
    query: '',
    status: 'idle', // idle | loading | ready | error
    hits: [],
    hitsFrom: null, // search | answer
    nextCursor: null,
    loadingMore: false,
    searchError: null, // {status, title, requestId}
    answersEnabled: false,
    answer: initialAnswerState(),
  };
}

const isAbort = (e) => e?.name === 'AbortError';

async function readProblem(response) {
  let body = null;
  try {
    body = await response.json();
  } catch {
    // Not JSON (a proxy error page): only the status is useful.
  }
  return parseProblem(body, response.status);
}

/**
 * @param {() => {fetch?: typeof fetch, endpoint: string, publicKey?: string, locale: string, answers: boolean, limit?: number}} getConfig
 * @param {{onChange: (state: object) => void, onEvent?: (name: string, detail: object) => void}} hooks
 */
export function createSession(getConfig, { onChange, onEvent = () => {} }) {
  const slot = createRequestSlot();
  const moreSlot = createRequestSlot();
  let state = initialSessionState();
  let seq = 0;

  const set = (patch) => {
    state = { ...state, ...patch };
    onChange(state);
  };
  const callFetch = (cfg, url, init) => (cfg.fetch ?? ((...a) => globalThis.fetch(...a)))(url, init);

  async function runSearch(cfg, query, token) {
    try {
      const [url, init] = buildRequest(cfg.endpoint, 'search', {
        query,
        locale: cfg.locale,
        limit: cfg.limit ?? DEFAULT_LIMIT,
        publicKey: cfg.publicKey,
        signal: token.signal,
      });
      const response = await callFetch(cfg, url, init);
      if (!response.ok) throw Object.assign(new Error('search failed'), { problem: await readProblem(response) });
      const data = await response.json();
      if (!token.isCurrent()) return;
      const hits = parseHits(data?.hits);
      set({
        status: 'ready',
        hits,
        hitsFrom: 'search',
        nextCursor: typeof data?.next_cursor === 'string' ? data.next_cursor : null,
        searchError: null,
      });
      onEvent('results', { query, count: hits.length, source: 'search' });
    } catch (e) {
      if (isAbort(e) || !token.isCurrent()) return;
      const problem = e.problem ?? { status: 0, title: '', requestId: '' };
      // The answer stream may already have delivered a usable list.
      set(state.hitsFrom ? { searchError: problem } : { status: 'error', searchError: problem });
      onEvent('error', { scope: 'search', status: problem.status });
    }
  }

  function applyAnswerEvent(type, data, token) {
    if (!token.isCurrent()) return;
    const answer = reduceAnswer(state.answer, type, data);
    if (answer === state.answer) return;
    const patch = { answer };
    if (type === 'results' && state.hitsFrom === null) {
      // /search has not answered yet: show the stream's list straight away.
      Object.assign(patch, { status: 'ready', hits: answer.hits, hitsFrom: 'answer' });
    }
    set(patch);
    if (answer.phase === 'done' || answer.phase === 'degraded') {
      onEvent('answer-done', { query: state.query, degraded: answer.degraded, reason: answer.reason });
    } else if (answer.phase === 'error' && type === 'error') {
      onEvent('error', { scope: 'answer', status: answer.error.status });
    }
  }

  async function runAnswer(cfg, query, token) {
    const fail = (problem) => {
      if (!token.isCurrent()) return;
      set({ answer: { ...state.answer, phase: 'error', error: problem } });
      onEvent('error', { scope: 'answer', status: problem.status });
    };
    try {
      const [url, init] = buildRequest(cfg.endpoint, 'answer', {
        query,
        locale: cfg.locale,
        limit: cfg.limit ?? DEFAULT_LIMIT,
        publicKey: cfg.publicKey,
        signal: token.signal,
        stream: true,
      });
      const response = await callFetch(cfg, url, init);
      if (!response.ok) return fail(await readProblem(response));
      if (!(response.headers.get('content-type') ?? '').includes('text/event-stream')) {
        // A proxy that answers 200 with HTML or JSON is not an SSE stream.
        return fail({ status: response.status, title: '', requestId: '' });
      }
      await readSse(response, ({ type, data }) => {
        let payload;
        try {
          payload = JSON.parse(data);
        } catch {
          return; // malformed event: ignore, keep the stream
        }
        applyAnswerEvent(type, payload, token);
      });
      if (!token.isCurrent()) return;
      // Stream closed without `done` or `error`: the connection was cut.
      const closed = interruptAnswer(state.answer);
      if (closed !== state.answer) {
        set({ answer: closed });
        onEvent('error', { scope: 'answer', status: 0 });
      }
    } catch (e) {
      if (isAbort(e) || !token.isCurrent()) return;
      const closed = interruptAnswer(state.answer);
      if (closed !== state.answer) {
        set({ answer: closed });
        onEvent('error', { scope: 'answer', status: 0 });
      }
    }
  }

  return {
    get state() {
      return state;
    },

    /** Start a new query; cancels the previous query's in-flight requests. */
    async search(rawQuery) {
      const query = String(rawQuery ?? '').trim();
      if (!query) return;
      const cfg = getConfig();
      const token = slot.begin();
      moreSlot.cancel();
      const answersEnabled = cfg.answers === true;
      state = {
        ...initialSessionState(),
        searchId: ++seq,
        query,
        status: 'loading',
        answersEnabled,
        answer: answersEnabled ? { ...initialAnswerState(), phase: 'streaming' } : initialAnswerState(),
      };
      onChange(state);
      onEvent('search', { query, locale: cfg.locale });
      await Promise.all([
        runSearch(cfg, query, token),
        answersEnabled ? runAnswer(cfg, query, token) : undefined,
      ]);
    },

    /** Append the next page of /search results (the answer stream has no cursor). */
    async loadMore() {
      if (!state.nextCursor || state.loadingMore || state.hitsFrom !== 'search') return;
      const cfg = getConfig();
      const query = state.query;
      const token = moreSlot.begin();
      set({ loadingMore: true });
      try {
        const [url, init] = buildRequest(cfg.endpoint, 'search', {
          query,
          locale: cfg.locale,
          limit: cfg.limit ?? DEFAULT_LIMIT,
          cursor: state.nextCursor,
          publicKey: cfg.publicKey,
          signal: token.signal,
        });
        const response = await callFetch(cfg, url, init);
        if (!response.ok) throw Object.assign(new Error('page failed'), { problem: await readProblem(response) });
        const data = await response.json();
        if (!token.isCurrent()) return;
        const known = new Set(state.hits.map((h) => h.id));
        const more = parseHits(data?.hits).filter((h) => !known.has(h.id));
        set({
          hits: [...state.hits, ...more],
          nextCursor: typeof data?.next_cursor === 'string' ? data.next_cursor : null,
          loadingMore: false,
          searchError: null,
        });
        onEvent('results', { query, count: state.hits.length, source: 'more' });
      } catch (e) {
        if (isAbort(e) || !token.isCurrent()) return;
        const problem = e.problem ?? { status: 0, title: '', requestId: '' };
        set({ loadingMore: false, searchError: problem });
        onEvent('error', { scope: 'search', status: problem.status });
      }
    },

    cancel() {
      slot.cancel();
      moreSlot.cancel();
    },
  };
}
