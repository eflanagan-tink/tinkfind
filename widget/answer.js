// Pure state for the /v1/answer stream. No DOM, no fetch.
// Every payload is validated: the stream is produced by an LLM pipeline and
// crosses a proxy, so a malformed event must be ignored, never trusted.

import { safeHttpUrl } from './urls.js';

const MAX_HITS = 50;
const MAX_GROUPS = 20;
const MAX_CITATIONS = 100;

export function initialAnswerState() {
  return {
    phase: 'idle', // idle | streaming | done | degraded | error
    degraded: false,
    reason: null,
    hits: [],
    groups: [], // [{position, title, hitIds}]
    summary: '',
    citations: new Map(), // marker -> {id, url, title}
    error: null, // {status, title, requestId}
  };
}

export function parseHit(h) {
  if (!h || typeof h !== 'object') return null;
  const { id, url, title, snippet, type, locale } = h;
  if (typeof id !== 'string' || typeof title !== 'string' || !safeHttpUrl(url)) return null;
  return {
    id,
    url,
    title,
    snippet: typeof snippet === 'string' ? snippet : '',
    type: typeof type === 'string' ? type : '',
    locale: typeof locale === 'string' ? locale : '',
  };
}

export function parseHits(list) {
  return Array.isArray(list) ? list.slice(0, MAX_HITS).map(parseHit).filter(Boolean) : [];
}

export function parseProblem(p, fallbackStatus = 0) {
  const o = p && typeof p === 'object' ? p : {};
  return {
    status: Number.isInteger(o.status) ? o.status : fallbackStatus,
    title: typeof o.title === 'string' ? o.title : '',
    requestId: typeof o.request_id === 'string' ? o.request_id : '',
  };
}

/**
 * Apply one SSE event to the answer state. Returns a new state object
 * (the input is never mutated); unknown or malformed events return it as is.
 * @param {ReturnType<typeof initialAnswerState>} state
 * @param {string} type SSE event name
 * @param {unknown} data parsed JSON payload
 */
export function reduceAnswer(state, type, data) {
  if (state.phase === 'done' || state.phase === 'degraded' || state.phase === 'error') {
    return state; // terminal: nothing follows `done` or `error`
  }
  const d = data && typeof data === 'object' ? data : {};
  switch (type) {
    case 'results':
      return {
        ...state,
        phase: 'streaming',
        degraded: d.degraded === true,
        hits: parseHits(d.hits),
      };
    case 'group': {
      if (!Number.isInteger(d.position) || typeof d.title !== 'string' || !Array.isArray(d.hit_ids)) {
        return state;
      }
      if (state.groups.length >= MAX_GROUPS) return state;
      const group = {
        position: d.position,
        title: d.title,
        hitIds: d.hit_ids.filter((x) => typeof x === 'string'),
      };
      return { ...state, groups: [...state.groups, group].sort((a, b) => a.position - b.position) };
    }
    case 'summary.delta':
      return typeof d.text === 'string' ? { ...state, summary: state.summary + d.text } : state;
    case 'citation': {
      if (!Number.isInteger(d.marker) || d.marker < 1 || typeof d.title !== 'string' || !safeHttpUrl(d.url)) {
        return state;
      }
      if (state.citations.size >= MAX_CITATIONS && !state.citations.has(d.marker)) return state;
      const citations = new Map(state.citations);
      citations.set(d.marker, { id: typeof d.id === 'string' ? d.id : '', url: d.url, title: d.title });
      return { ...state, citations };
    }
    case 'done': {
      const degraded = d.degraded === true || state.degraded;
      return degraded
        ? {
            ...state,
            phase: 'degraded',
            degraded: true,
            reason: typeof d.reason === 'string' ? d.reason : state.reason,
            // The contract says to discard a partial summary and show plain results.
            summary: '',
            groups: [],
            citations: new Map(),
          }
        : { ...state, phase: 'done', reason: null };
    }
    case 'error':
      return { ...state, phase: 'error', error: parseProblem(d), summary: '', groups: [] };
    default:
      return state;
  }
}

/** The stream ended (or the connection dropped) before `done` / `error`. */
export function interruptAnswer(state) {
  if (state.phase !== 'streaming' && state.phase !== 'idle') return state;
  return { ...state, phase: 'error', error: { status: 0, title: '', requestId: '' }, summary: '', groups: [] };
}

/**
 * Hits grouped as the LLM organised them. Unknown ids are ignored, a hit is
 * shown once, hits in no group follow in rank order (`rest`).
 * @returns {{groups: {title: string, hits: object[]}[], rest: object[]}}
 */
export function organise(hits, groups) {
  const byId = new Map(hits.map((h) => [h.id, h]));
  const used = new Set();
  const out = [];
  for (const g of groups) {
    const members = [];
    for (const id of g.hitIds) {
      const hit = byId.get(id);
      if (hit && !used.has(id)) {
        used.add(id);
        members.push(hit);
      }
    }
    if (members.length) out.push({ title: g.title, hits: members });
  }
  return { groups: out, rest: hits.filter((h) => !used.has(h.id)) };
}

/** URLs the markdown renderer may link to: results and citations only. */
export function allowedUrlSet(...hitLists) {
  const urls = new Set();
  for (const list of hitLists) for (const h of list) urls.add(h.url);
  return urls;
}

/**
 * Cancels the previous operation when a new one starts. `begin()` aborts the
 * in-flight controller and returns a token; a late callback checks
 * `token.isCurrent()` before touching state, so a slow stale response can
 * never overwrite a newer one.
 */
export function createRequestSlot() {
  let controller = null;
  return {
    begin() {
      controller?.abort();
      const mine = new AbortController();
      controller = mine;
      return { signal: mine.signal, isCurrent: () => controller === mine && !mine.signal.aborted };
    },
    cancel() {
      controller?.abort();
      controller = null;
    },
  };
}

/**
 * Splits a growing text into announcements for a screen-reader live region:
 * `next(text, final)` returns the not-yet-announced text up to the last
 * sentence or line end (all of it when `final`), or '' if no sentence is
 * complete yet. Keeps its own cursor, so each character is announced once.
 */
export function createSentenceChunker() {
  let offset = 0;
  return {
    next(text, final = false) {
      if (text.length < offset) offset = 0; // the text was replaced
      const pending = text.slice(offset);
      let end = -1;
      if (final) {
        end = pending.length;
      } else {
        const re = /[.!?…][)"'»\]]*(?:\s|$)|\n/g;
        let m;
        while ((m = re.exec(pending))) end = m.index + m[0].length;
      }
      if (end <= 0) return '';
      offset += end;
      return pending.slice(0, end);
    },
    reset() {
      offset = 0;
    },
  };
}
