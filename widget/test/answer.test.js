import test from 'node:test';
import assert from 'node:assert/strict';
import {
  initialAnswerState,
  reduceAnswer,
  interruptAnswer,
  organise,
  createRequestSlot,
  createSentenceChunker,
  parseHits,
} from '../answer.js';

const hit = (n) => ({ id: `${n}:en`, url: `https://www.example.com/${n}`, title: `Doc ${n}`, snippet: 's', score: 0.5, type: 'page', locale: 'en' });
const run = (events) => events.reduce((s, [type, data]) => reduceAnswer(s, type, data), initialAnswerState());

test('a normal stream accumulates summary fragments, groups and citations', () => {
  const s = run([
    ['results', { degraded: false, hits: [hit(1), hit(2)] }],
    ['group', { position: 2, title: 'B', hit_ids: ['2:en'] }],
    ['group', { position: 1, title: 'A', hit_ids: ['1:en'] }],
    ['summary.delta', { text: 'Hello [' }],
    ['summary.delta', { text: '1] world' }],
    ['citation', { marker: 1, id: '1:en', url: 'https://www.example.com/1', title: 'Doc 1' }],
    ['done', { degraded: false, reason: null }],
  ]);
  assert.equal(s.phase, 'done');
  assert.equal(s.summary, 'Hello [1] world');
  assert.deepEqual(s.groups.map((g) => g.title), ['A', 'B']);
  assert.equal(s.citations.get(1).url, 'https://www.example.com/1');
});

test('degraded `done` discards a partial summary and keeps the plain results', () => {
  const s = run([
    ['results', { degraded: false, hits: [hit(1)] }],
    ['summary.delta', { text: 'partial' }],
    ['citation', { marker: 1, id: '1:en', url: 'https://www.example.com/1', title: 'Doc 1' }],
    ['done', { degraded: true, reason: 'llm_timeout' }],
  ]);
  assert.equal(s.phase, 'degraded');
  assert.equal(s.reason, 'llm_timeout');
  assert.equal(s.summary, '');
  assert.equal(s.citations.size, 0);
  assert.equal(s.hits.length, 1);
});

test('degraded `results` is honoured even if `done` forgets the flag', () => {
  const s = run([['results', { degraded: true, hits: [hit(1)] }], ['done', { degraded: false, reason: null }]]);
  assert.equal(s.phase, 'degraded');
});

test('an error event keeps the results and drops the partial summary; nothing follows a terminal event', () => {
  const s = run([
    ['results', { degraded: false, hits: [hit(1)] }],
    ['summary.delta', { text: 'partial' }],
    ['error', { type: 'urn:x', title: 'Internal error', status: 500, request_id: 'abc' }],
    ['summary.delta', { text: ' ignored' }],
    ['done', { degraded: false, reason: null }],
  ]);
  assert.equal(s.phase, 'error');
  assert.deepEqual(s.error, { status: 500, title: 'Internal error', requestId: 'abc' });
  assert.equal(s.summary, '');
  assert.equal(s.hits.length, 1);
});

test('malformed or hostile payloads are ignored', () => {
  const s = run([
    ['results', { degraded: false, hits: [hit(1), { id: 'x', url: 'javascript:alert(1)', title: 't' }, null, 'str', { id: 1 }] }],
    ['group', { position: 'one', title: 't', hit_ids: [] }],
    ['group', { position: 1, title: 't', hit_ids: 'nope' }],
    ['summary.delta', { text: 42 }],
    ['summary.delta', null],
    ['citation', { marker: 1, id: 'x', url: 'javascript:alert(1)', title: 't' }],
    ['citation', { marker: 0, id: 'x', url: 'https://www.example.com/1', title: 't' }],
    ['unknown-event', {}],
  ]);
  assert.equal(s.hits.length, 1);
  assert.equal(s.groups.length, 0);
  assert.equal(s.summary, '');
  assert.equal(s.citations.size, 0);
  assert.equal(parseHits('not an array').length, 0);
});

test('the reducer never mutates its input', () => {
  const before = initialAnswerState();
  const frozen = Object.freeze({ ...before });
  assert.doesNotThrow(() => reduceAnswer(frozen, 'summary.delta', { text: 'x' }));
  assert.equal(before.summary, '');
});

test('a stream that ends without done or error is an interruption', () => {
  const streaming = run([['results', { degraded: false, hits: [hit(1)] }], ['summary.delta', { text: 'cut off' }]]);
  const s = interruptAnswer(streaming);
  assert.equal(s.phase, 'error');
  assert.equal(s.summary, '');
  assert.equal(interruptAnswer(run([['results', { degraded: false, hits: [] }], ['done', { degraded: false }]])).phase, 'done');
});

test('organise: ignores unknown ids, shows a hit once, appends ungrouped hits in rank order', () => {
  const hits = [hit(1), hit(2), hit(3), hit(4)];
  const { groups, rest } = organise(hits, [
    { position: 1, title: 'A', hitIds: ['3:en', 'ghost', '1:en'] },
    { position: 2, title: 'B', hitIds: ['1:en'] }, // already used: group disappears
    { position: 3, title: 'C', hitIds: ['ghost'] },
  ]);
  assert.deepEqual(groups.map((g) => [g.title, g.hits.map((h) => h.id)]), [['A', ['3:en', '1:en']]]);
  assert.deepEqual(rest.map((h) => h.id), ['2:en', '4:en']);
});

test('request slot: beginning a new request aborts the previous one and marks it stale', () => {
  const slot = createRequestSlot();
  const first = slot.begin();
  assert.equal(first.isCurrent(), true);
  const second = slot.begin();
  assert.equal(first.signal.aborted, true);
  assert.equal(first.isCurrent(), false);
  assert.equal(second.isCurrent(), true);
  slot.cancel();
  assert.equal(second.signal.aborted, true);
  assert.equal(second.isCurrent(), false);
});

test('sentence chunker announces only complete sentences, each character once', () => {
  const c = createSentenceChunker();
  assert.equal(c.next('You can change'), '');
  assert.equal(c.next('You can change your ticket. Fees dep'), 'You can change your ticket. ');
  assert.equal(c.next('You can change your ticket. Fees dep'), '');
  assert.equal(c.next('You can change your ticket. Fees depend [2].\n\n- item'), 'Fees depend [2].\n\n');
  assert.equal(c.next('You can change your ticket. Fees depend [2].\n\n- item', true), '- item');
  assert.equal(c.next('You can change your ticket. Fees depend [2].\n\n- item', true), '');
});

test('sentence chunker does not split decimals', () => {
  const c = createSentenceChunker();
  assert.equal(c.next('Version 3.5 is'), '');
});
