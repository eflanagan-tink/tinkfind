// Search session: runs /answer (or /search) for the current query, cancels the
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
const MAX_SEARCH_LIMIT = 50; // /v1/search `limit` maximum (openapi.yaml)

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
    canLoadMore: false, // "Show more results" can fetch another page
    loadingMore: false,
    searchError: null, // {status, title, requestId}
    answersEnabled: false,
    answer: initialAnswerState(),
  };
}

const isAbort = (e) => e?.name === 'AbortError';
const toProblem = (e) => e?.problem ?? { status: 0, title: '', requestId: '' };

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
  const pageLimit = (cfg) => cfg.limit ?? DEFAULT_LIMIT;
  const send = (cfg, path, query, token, extra = {}) => {
    const [url, init] = buildRequest(cfg.endpoint, path, {
      query,
      locale: cfg.locale,
      limit: pageLimit(cfg),
      publicKey: cfg.publicKey,
      signal: token.signal,
      ...extra,
    });
    return (cfg.fetch ?? ((...a) => globalThis.fetch(...a)))(url, init);
  };

  /** One page of /search. Throws an Error carrying `problem` on an HTTP failure. */
  async function fetchPage(cfg, query, token, extra) {
    const response = await send(cfg, 'search', query, token, extra);
    if (!response.ok) throw Object.assign(new Error('search failed'), { problem: await readProblem(response) });
    const data = await response.json();
    return { hits: parseHits(data?.hits), nextCursor: typeof data?.next_cursor === 'string' ? data.next_cursor : null };
  }

  /** First page from /search: used when answers are off, and as the fallback when the stream fails first. */
  async function runSearch(cfg, query, token) {
    try {
      const { hits, nextCursor } = await fetchPage(cfg, query, token);
      if (!token.isCurrent()) return;
      set({ status: 'ready', hits, hitsFrom: 'search', nextCursor, canLoadMore: nextCursor !== null, searchError: null });
      onEvent('results', { query, count: hits.length, source: 'search' });
    } catch (e) {
      if (isAbort(e) || !token.isCurrent()) return;
      const problem = toProblem(e);
      set({ status: 'error', searchError: problem });
      onEvent('error', { scope: 'search', status: problem.status });
    }
  }

  function applyAnswerEvent(type, data, token, cfg) {
    if (!token.isCurrent()) return;
    const answer = reduceAnswer(state.answer, type, data);
    if (answer === state.answer) return;
    const patch = { answer };
    const firstPage = type === 'results' && state.hitsFrom === null;
    if (firstPage) {
      // The first page of hits comes from the stream and /search is skipped.
      // The stream has no cursor, so a full page is the sign that more may exist.
      Object.assign(patch, {
        status: 'ready',
        hits: answer.hits,
        hitsFrom: 'answer',
        canLoadMore: answer.hits.length >= pageLimit(cfg),
      });
    }
    set(patch);
    if (firstPage) onEvent('results', { query: state.query, count: answer.hits.length, source: 'search' });
    if (answer.phase === 'done' || answer.phase === 'degraded') {
      onEvent('answer-done', { query: state.query, degraded: answer.degraded, reason: answer.reason });
    } else if (answer.phase === 'error' && type === 'error') {
      onEvent('error', { scope: 'answer', status: answer.error.status });
    }
  }

  /** The stream ended or the connection dropped before `done` / `error`. */
  function interrupt(token) {
    if (!token.isCurrent()) return;
    const closed = interruptAnswer(state.answer);
    if (closed === state.answer) return;
    set({ answer: closed });
    onEvent('error', { scope: 'answer', status: 0 });
  }

  function failAnswer(token, problem) {
    if (!token.isCurrent()) return;
    set({ answer: { ...state.answer, phase: 'error', error: problem } });
    onEvent('error', { scope: 'answer', status: problem.status });
  }

  async function streamAnswer(cfg, query, token) {
    try {
      const response = await send(cfg, 'answer', query, token, { stream: true });
      if (!response.ok) return failAnswer(token, await readProblem(response));
      if (!(response.headers.get('content-type') ?? '').includes('text/event-stream')) {
        // A proxy that answers 200 with HTML or JSON is not an SSE stream.
        return failAnswer(token, { status: response.status, title: '', requestId: '' });
      }
      await readSse(response, ({ type, data }) => {
        let payload;
        try {
          payload = JSON.parse(data);
        } catch {
          return; // malformed event: ignore, keep the stream
        }
        applyAnswerEvent(type, payload, token, cfg);
      });
      interrupt(token);
    } catch (e) {
      if (!isAbort(e)) interrupt(token);
    }
  }

  async function runAnswer(cfg, query, token) {
    await streamAnswer(cfg, query, token);
    // The stream failed before its `results` event: still show the plain list.
    if (token.isCurrent() && state.hitsFrom === null) await runSearch(cfg, query, token);
  }

  return {
    get state() {
      return state;
    },

    /**
     * Start a new query; cancels the previous query's in-flight requests.
     * Answers on: /answer alone supplies the first page of hits (its `results`
     * event) and the summary. Answers off: /search only.
     */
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
      await (answersEnabled ? runAnswer : runSearch)(cfg, query, token);
    },

    /**
     * Append the next page of /search results. Hits that came from the answer
     * stream have no cursor, so the first extra page re-reads /search from the
     * top, wide enough to cover what is shown, and keeps only the new hits.
     */
    async loadMore() {
      if (!state.canLoadMore || state.loadingMore) return;
      const cfg = getConfig();
      const query = state.query;
      const token = moreSlot.begin();
      const extra = state.nextCursor
        ? { cursor: state.nextCursor }
        : { limit: Math.min(MAX_SEARCH_LIMIT, state.hits.length + pageLimit(cfg)) };
      set({ loadingMore: true });
      try {
        const { hits, nextCursor } = await fetchPage(cfg, query, token, extra);
        if (!token.isCurrent()) return;
        const known = new Set(state.hits.map((h) => h.id));
        set({
          hits: [...state.hits, ...hits.filter((h) => !known.has(h.id))],
          nextCursor,
          canLoadMore: nextCursor !== null,
          loadingMore: false,
          searchError: null,
        });
        onEvent('results', { query, count: state.hits.length, source: 'more' });
      } catch (e) {
        if (isAbort(e) || !token.isCurrent()) return;
        const problem = toProblem(e);
        set({ loadingMore: false, searchError: problem });
        onEvent('error', { scope: 'search', status: problem.status });
      }
    },

    /**
     * Abort the in-flight requests and settle the state they would have
     * settled, so nothing stays "loading" (the aborted handlers return early).
     */
    cancel() {
      slot.cancel();
      moreSlot.cancel();
      const patch = {};
      if (state.loadingMore) patch.loadingMore = false;
      if (state.status === 'loading') patch.status = 'idle';
      if (state.answer.phase === 'streaming') patch.answer = interruptAnswer(state.answer);
      if (Object.keys(patch).length) set(patch);
    },
  };
}
