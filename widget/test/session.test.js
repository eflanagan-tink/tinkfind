import test from 'node:test';
import assert from 'node:assert/strict';
import { createSession, buildRequest } from '../session.js';

const hit = (n) => ({ id: `${n}:en`, url: `https://www.example.com/${n}`, title: `Doc ${n}`, snippet: 's', score: 0.5, type: 'page', locale: 'en' });
const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;
const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

/** Stream whose events are released one at a time by the test. */
function controlledStream(signal) {
  let ctrl;
  const body = new ReadableStream({
    start(c) {
      ctrl = c;
      signal?.addEventListener('abort', () => c.error(new DOMException('Aborted', 'AbortError')));
    },
  });
  const enc = new TextEncoder();
  return {
    response: new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } }),
    send: (event, data) => ctrl.enqueue(enc.encode(sse(event, data))),
    close: () => ctrl.close(),
  };
}

const tick = () => new Promise((r) => setTimeout(r, 5));

function makeSession(fetchImpl, overrides = {}) {
  const events = [];
  const changes = [];
  const session = createSession(
    () => ({ fetch: fetchImpl, endpoint: '/ai-search/v1/', locale: 'en', answers: true, ...overrides }),
    { onChange: (s) => changes.push(s), onEvent: (name, detail) => events.push([name, detail]) },
  );
  return { session, events, changes };
}

test('buildRequest: public key header only when configured; no secret or end-user IP from the browser', () => {
  const [url, init] = buildRequest('/ai-search/v1/', 'answer', { query: 'q', locale: 'fr', limit: 10, stream: true });
  assert.equal(url, '/ai-search/v1/answer');
  assert.equal(init.method, 'POST');
  assert.equal(init.headers.Accept, 'text/event-stream');
  assert.equal('X-Search-Key' in init.headers, false);
  assert.equal('Authorization' in init.headers, false);
  assert.equal('X-End-User-IP' in init.headers, false);
  assert.deepEqual(JSON.parse(init.body), { query: 'q', locale: 'fr', limit: 10 });
  const [, withKey] = buildRequest('https://core.example', 'search', { query: 'q', locale: 'en', limit: 5, publicKey: 'pk_123', cursor: 'c1' });
  assert.equal(withKey.headers['X-Search-Key'], 'pk_123');
  assert.equal(JSON.parse(withKey.body).cursor, 'c1');
});

test('answers on: the stream supplies the first page, /search is not called, and the summary completes', async () => {
  const urls = [];
  let answer;
  const fetchImpl = async (url, init) => {
    urls.push(url);
    answer = controlledStream(init.signal);
    return answer.response;
  };
  const { session, events } = makeSession(fetchImpl);
  const done = session.search('  change ticket ');
  await tick();
  assert.equal(session.state.status, 'loading', 'nothing to show before the results event');
  answer.send('results', { degraded: false, hits: [hit(1), hit(2)] });
  await tick();
  assert.equal(session.state.status, 'ready');
  assert.equal(session.state.hitsFrom, 'answer');
  assert.equal(session.state.hits.length, 2);
  assert.equal(session.state.answer.phase, 'streaming');
  answer.send('summary.delta', { text: 'Hello [1]' });
  answer.send('done', { degraded: false, reason: null });
  answer.close();
  await done;
  assert.deepEqual(urls, ['/ai-search/v1/answer']);
  assert.equal(session.state.query, 'change ticket');
  assert.equal(session.state.answer.phase, 'done');
  assert.equal(session.state.answer.summary, 'Hello [1]');
  assert.deepEqual(events.map((e) => e[0]), ['search', 'results', 'answer-done']);
  assert.deepEqual(events[1], ['results', { query: 'change ticket', count: 2, source: 'search' }]);
});

test('a new query aborts the in-flight answer stream and ignores its late events', async () => {
  const streams = [];
  const signals = [];
  const fetchImpl = async (url, init) => {
    if (url.endsWith('/search')) return json(200, { hits: [hit(streams.length + 1)], next_cursor: null });
    signals.push(init.signal);
    const s = controlledStream(init.signal);
    streams.push(s);
    return s.response;
  };
  const { session } = makeSession(fetchImpl);
  const first = session.search('first');
  await tick();
  streams[0].send('results', { degraded: false, hits: [hit(1)] });
  streams[0].send('summary.delta', { text: 'OLD ' });
  await tick();
  assert.equal(session.state.answer.summary, 'OLD ');

  const second = session.search('second');
  assert.equal(signals[0].aborted, true, 'previous answer request aborted');
  assert.equal(session.state.query, 'second');
  assert.equal(session.state.answer.summary, '', 'state reset for the new query');
  await tick();

  // A late event from the old stream (already in flight) must not leak in.
  try { streams[0].send('summary.delta', { text: 'LATE ' }); } catch { /* stream already errored */ }
  streams[1].send('results', { degraded: false, hits: [hit(2)] });
  streams[1].send('summary.delta', { text: 'NEW' });
  streams[1].send('done', { degraded: false, reason: null });
  streams[1].close();
  await Promise.all([first, second]);
  assert.equal(session.state.answer.summary, 'NEW');
  assert.equal(session.state.hits[0].id, '2:en');
});

test('a slow stale /search response cannot overwrite a newer query', async () => {
  const resolvers = {};
  const fetchImpl = (url, init) =>
    url.endsWith('/search')
      ? new Promise((resolve) => {
          const q = JSON.parse(init.body).query;
          resolvers[q] = () => resolve(json(200, { hits: [hit(q === 'old' ? 1 : 2)], next_cursor: null }));
        })
      : new Promise(() => {});
  const { session } = makeSession(fetchImpl, { answers: false });
  const old = session.search('old');
  const fresh = session.search('new');
  resolvers.new();
  await fresh;
  resolvers.old(); // the old one resolves after the new one
  await old;
  assert.equal(session.state.hits[0].id, '2:en');
});

test('degraded: results stay, no summary, the state says why', async () => {
  const fetchImpl = async (url) =>
    url.endsWith('/search')
      ? json(200, { hits: [hit(1)], next_cursor: null })
      : new Response(sse('results', { degraded: true, hits: [hit(1)] }) + sse('done', { degraded: true, reason: 'llm_unavailable' }), {
          headers: { 'Content-Type': 'text/event-stream' },
        });
  const { session, events } = makeSession(fetchImpl);
  await session.search('q');
  assert.equal(session.state.answer.phase, 'degraded');
  assert.equal(session.state.answer.reason, 'llm_unavailable');
  assert.equal(session.state.hits.length, 1);
  assert.deepEqual(events.find((e) => e[0] === 'answer-done'), ['answer-done', { query: 'q', degraded: true, reason: 'llm_unavailable' }]);
});

test('an answer failure (HTTP 429, error event, cut stream, non-SSE 200) never breaks the results list', async () => {
  const answerResponses = {
    http429: () => json(429, { type: 'urn:tink:ai-search:problem:rate-limited', title: 'Too many requests', status: 429, request_id: 'r1' }),
    errorEvent: () => new Response(sse('results', { degraded: false, hits: [hit(1)] }) + sse('summary.delta', { text: 'x' }) + sse('error', { title: 'Internal error', status: 500 }), { headers: { 'Content-Type': 'text/event-stream' } }),
    cut: () => new Response(sse('results', { degraded: false, hits: [hit(1)] }) + sse('summary.delta', { text: 'x' }), { headers: { 'Content-Type': 'text/event-stream' } }),
    html200: () => new Response('<html>proxy error</html>', { status: 200, headers: { 'Content-Type': 'text/html' } }),
  };
  for (const [name, make] of Object.entries(answerResponses)) {
    const fetchImpl = async (url) => (url.endsWith('/search') ? json(200, { hits: [hit(1)], next_cursor: null }) : make());
    const { session } = makeSession(fetchImpl);
    await session.search('q');
    assert.equal(session.state.status, 'ready', name);
    assert.equal(session.state.hits.length, 1, name);
    assert.equal(session.state.answer.phase, 'error', name);
    assert.equal(session.state.answer.summary, '', name);
  }
});

test('the 429 problem is exposed with its status and request id', async () => {
  const fetchImpl = async (url) =>
    url.endsWith('/search')
      ? json(200, { hits: [], next_cursor: null })
      : json(429, { title: 'Too many requests', status: 429, request_id: 'r1' });
  const { session } = makeSession(fetchImpl);
  await session.search('q');
  assert.deepEqual(session.state.answer.error, { status: 429, title: 'Too many requests', requestId: 'r1' });
});

test('the stream failing before `results` falls back to /search so the list still shows', async () => {
  const stories = {
    http503: () => json(503, { title: 'Unavailable', status: 503 }),
    html200: () => new Response('<html>proxy</html>', { status: 200, headers: { 'Content-Type': 'text/html' } }),
    errorEvent: () => new Response(sse('error', { title: 'Internal error', status: 500 }), { headers: { 'Content-Type': 'text/event-stream' } }),
    cutBeforeResults: () => new Response('', { headers: { 'Content-Type': 'text/event-stream' } }),
    network: () => { throw new TypeError('network down'); },
  };
  for (const [name, make] of Object.entries(stories)) {
    const urls = [];
    const fetchImpl = async (url) => {
      urls.push(url);
      return url.endsWith('/search') ? json(200, { hits: [hit(7)], next_cursor: null }) : make();
    };
    const { session, events } = makeSession(fetchImpl);
    await session.search('q');
    assert.deepEqual(urls, ['/ai-search/v1/answer', '/ai-search/v1/search'], name);
    assert.equal(session.state.status, 'ready', name);
    assert.equal(session.state.hitsFrom, 'search', name);
    assert.equal(session.state.hits[0].id, '7:en', name);
    assert.equal(session.state.answer.phase, 'error', name);
    assert.equal(events.filter((e) => e[0] === 'results').length, 1, name);
  }
});

test('the stream failing after `results` does not trigger /search', async () => {
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    return new Response(sse('results', { degraded: false, hits: [hit(1)] }) + sse('error', { title: 'x', status: 500 }), {
      headers: { 'Content-Type': 'text/event-stream' },
    });
  };
  const { session } = makeSession(fetchImpl);
  await session.search('q');
  assert.deepEqual(urls, ['/ai-search/v1/answer']);
  assert.equal(session.state.hitsFrom, 'answer');
  assert.equal(session.state.answer.phase, 'error');
});

test('a stale fallback /search is not started once a newer query began', async () => {
  const urls = [];
  const fetchImpl = async (url, init) => {
    urls.push([url, JSON.parse(init.body).query]);
    if (url.endsWith('/search')) return json(200, { hits: [hit(2)], next_cursor: null });
    return JSON.parse(init.body).query === 'old' ? json(503, { title: 'x', status: 503 }) : new Promise(() => {});
  };
  const { session } = makeSession(fetchImpl);
  const old = session.search('old');
  session.search('new');
  await old;
  assert.deepEqual(urls.filter(([u]) => u.endsWith('/search')), []);
  session.cancel();
});

test('if both fail, the list shows an error state; a network error is status 0', async () => {
  const { session } = makeSession(async () => {
    throw new TypeError('network down');
  });
  await session.search('q');
  assert.equal(session.state.status, 'error');
  assert.equal(session.state.searchError.status, 0);
});

test('answers=false calls /search only', async () => {
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    return json(200, { hits: [hit(1)], next_cursor: null });
  };
  const { session } = makeSession(fetchImpl, { answers: false });
  await session.search('q');
  assert.deepEqual(urls, ['/ai-search/v1/search']);
  assert.equal(session.state.answersEnabled, false);
});

test('loadMore appends the next page, de-duplicates, and sends the cursor to /search only', async () => {
  const bodies = [];
  const fetchImpl = async (url, init) => {
    bodies.push([url, JSON.parse(init.body)]);
    const cursor = JSON.parse(init.body).cursor;
    return json(200, cursor
      ? { hits: [hit(2), hit(3)], next_cursor: null }
      : { hits: [hit(1), hit(2)], next_cursor: 'c1' });
  };
  const { session } = makeSession(fetchImpl, { answers: false });
  await session.search('q');
  assert.equal(session.state.nextCursor, 'c1');
  await session.loadMore();
  assert.deepEqual(session.state.hits.map((h) => h.id), ['1:en', '2:en', '3:en']);
  assert.equal(session.state.nextCursor, null);
  assert.equal(bodies[1][1].cursor, 'c1');
});

test('answers=false never calls /answer', async () => {
  const urls = [];
  const fetchImpl = async (url) => {
    urls.push(url);
    return json(200, { hits: [hit(1)], next_cursor: null });
  };
  const { session } = makeSession(fetchImpl, { answers: false });
  await session.search('q');
  assert.deepEqual(urls, ['/ai-search/v1/search']);
  assert.equal(session.state.hitsFrom, 'search');
  assert.equal(session.state.answer.phase, 'idle');
});

test('loadMore after an answer-sourced first page: /search from the top, wide enough, only new hits, then the cursor', async () => {
  const requests = [];
  const fetchImpl = async (url, init) => {
    const body = JSON.parse(init.body);
    requests.push([url, body]);
    if (url.endsWith('/answer')) {
      return new Response(sse('results', { degraded: false, hits: [hit(1), hit(2)] }) + sse('done', { degraded: false, reason: null }), {
        headers: { 'Content-Type': 'text/event-stream' },
      });
    }
    return json(200, body.cursor
      ? { hits: [hit(5)], next_cursor: null }
      : { hits: [hit(1), hit(2), hit(3), hit(4)], next_cursor: 'c4' });
  };
  const { session } = makeSession(fetchImpl, { limit: 2 });
  await session.search('q');
  assert.equal(session.state.nextCursor, null, 'the stream carries no cursor');
  assert.equal(session.state.canLoadMore, true, 'a full page means there may be more');
  await session.loadMore();
  assert.equal(requests[1][0], '/ai-search/v1/search');
  assert.equal(requests[1][1].cursor, undefined);
  assert.equal(requests[1][1].limit, 4, 'shown hits + one page');
  assert.deepEqual(session.state.hits.map((h) => h.id), ['1:en', '2:en', '3:en', '4:en']);
  assert.equal(session.state.canLoadMore, true);
  await session.loadMore();
  assert.equal(requests[2][1].cursor, 'c4');
  assert.deepEqual(session.state.hits.map((h) => h.id), ['1:en', '2:en', '3:en', '4:en', '5:en']);
  assert.equal(session.state.canLoadMore, false);
});

test('a short answer-sourced page offers no "show more"', async () => {
  const fetchImpl = async () =>
    new Response(sse('results', { degraded: false, hits: [hit(1)] }) + sse('done', { degraded: false, reason: null }), {
      headers: { 'Content-Type': 'text/event-stream' },
    });
  const { session } = makeSession(fetchImpl);
  await session.search('q');
  assert.equal(session.state.canLoadMore, false);
});
