import test from 'node:test';
import assert from 'node:assert/strict';
import { SseParser, readSse } from '../sse.js';

function collect() {
  const events = [];
  return { events, parser: new SseParser((e) => events.push(e)) };
}

const WIRE =
  'event: results\ndata: {"a":1}\n\n' +
  ': keepalive\n\n' +
  'event: summary.delta\ndata: {"text":"bonjour"}\n\n' +
  'event: done\ndata: {"degraded":false}\n\n';

const EXPECTED = [
  { type: 'results', data: '{"a":1}', id: '' },
  { type: 'summary.delta', data: '{"text":"bonjour"}', id: '' },
  { type: 'done', data: '{"degraded":false}', id: '' },
];

test('parses events and ignores comment lines', () => {
  const { events, parser } = collect();
  parser.push(WIRE);
  assert.deepEqual(events, EXPECTED);
});

test('same result for every possible two-chunk split and for one byte at a time', () => {
  for (let cut = 0; cut <= WIRE.length; cut++) {
    const { events, parser } = collect();
    parser.push(WIRE.slice(0, cut));
    parser.push(WIRE.slice(cut));
    assert.deepEqual(events, EXPECTED, `split at ${cut}`);
  }
  const { events, parser } = collect();
  for (const ch of WIRE) parser.push(ch);
  assert.deepEqual(events, EXPECTED);
});

test('CRLF stream, including a CRLF split between chunks', () => {
  const crlf = WIRE.replace(/\n/g, '\r\n');
  for (let cut = 0; cut <= crlf.length; cut++) {
    const { events, parser } = collect();
    parser.push(crlf.slice(0, cut));
    parser.push(crlf.slice(cut));
    assert.deepEqual(events, EXPECTED, `split at ${cut}`);
  }
});

test('lone CR line endings (a final CR is held until the next byte or end of stream)', () => {
  const { events, parser } = collect();
  parser.push('event: x\rdata: 1\r\r');
  assert.deepEqual(events, []);
  parser.end();
  assert.deepEqual(events, [{ type: 'x', data: '1', id: '' }]);
});

test('multi-line data is joined with newlines; one optional space is stripped', () => {
  const { events, parser } = collect();
  parser.push('data: line one\ndata:line two\ndata:  indented\ndata\n\n');
  assert.equal(events.length, 1);
  assert.equal(events[0].type, 'message');
  assert.equal(events[0].data, 'line one\nline two\n indented\n');
});

test('an event without data lines is not dispatched, and does not leak its type', () => {
  const { events, parser } = collect();
  parser.push('event: ghost\n\ndata: next\n\n');
  assert.deepEqual(events, [{ type: 'message', data: 'next', id: '' }]);
});

test('an unterminated event at end of stream is discarded', () => {
  const { events, parser } = collect();
  parser.push('event: done\ndata: {"degraded":false}');
  parser.end();
  assert.deepEqual(events, []);
});

test('leading BOM is ignored', () => {
  const { events, parser } = collect();
  parser.push('﻿data: x\n\n');
  assert.deepEqual(events, [{ type: 'message', data: 'x', id: '' }]);
});

test('readSse decodes multi-byte characters split across byte chunks', async () => {
  const bytes = new TextEncoder().encode('event: summary.delta\ndata: {"text":"é à — 日本"}\n\n');
  const body = new ReadableStream({
    start(c) {
      for (let i = 0; i < bytes.length; i += 3) c.enqueue(bytes.slice(i, i + 3));
      c.close();
    },
  });
  const events = [];
  await readSse(new Response(body), (e) => events.push(e));
  assert.equal(JSON.parse(events[0].data).text, 'é à — 日本');
});

test('readSse rejects with AbortError when the stream is aborted mid-way', async () => {
  const controller = new AbortController();
  const body = new ReadableStream({
    start(c) {
      c.enqueue(new TextEncoder().encode('data: 1\n\n'));
      controller.signal.addEventListener('abort', () => c.error(new DOMException('Aborted', 'AbortError')));
    },
  });
  const seen = [];
  const reading = readSse(new Response(body), (e) => {
    seen.push(e.data);
    controller.abort();
  });
  await assert.rejects(reading, { name: 'AbortError' });
  assert.deepEqual(seen, ['1']);
});
