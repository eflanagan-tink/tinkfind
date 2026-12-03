// Incremental parser for `text/event-stream` (WHATWG HTML, "Server-sent events").
// Pure: no DOM, no fetch. Handles chunk boundaries anywhere (inside a CRLF pair,
// a field name or a JSON payload), multi-line `data:`, comment lines, CR / LF /
// CRLF line endings and a leading BOM. Multi-byte characters split across
// chunks are handled by `readSse` (streaming TextDecoder).

export class SseParser {
  #onEvent;
  #buffer = '';
  #started = false;
  #data = [];
  #hasData = false;
  #type = '';
  #lastId = '';

  /** @param {(event: {type: string, data: string, id: string}) => void} onEvent */
  constructor(onEvent) {
    this.#onEvent = onEvent;
  }

  /** Feed the next decoded text chunk. */
  push(chunk) {
    if (!chunk) return;
    this.#buffer += chunk;
    if (!this.#started) {
      this.#buffer = this.#buffer.replace(/^﻿/, '');
      this.#started = true;
    }
    // A trailing CR may be the first half of a CRLF: keep it for the next chunk.
    const hold = this.#buffer.endsWith('\r') ? '\r' : '';
    const usable = hold ? this.#buffer.slice(0, -1) : this.#buffer;
    const lines = usable.split(/\r\n|\n|\r/);
    // The last element is an unterminated line ('' when usable ends with a terminator).
    this.#buffer = lines.pop() + hold;
    for (const line of lines) this.#line(line);
  }

  /**
   * End of stream. Per the SSE spec an event that was not terminated by a blank
   * line is discarded; only a pending lone CR (a final line terminator) counts.
   */
  end() {
    if (this.#buffer === '\r') this.#line('');
    this.#buffer = '';
    this.#reset();
  }

  #reset() {
    this.#data = [];
    this.#hasData = false;
    this.#type = '';
  }

  #line(line) {
    if (line === '') {
      // A blank line dispatches the event, unless no data line was seen.
      if (this.#hasData) {
        this.#onEvent({
          type: this.#type || 'message',
          data: this.#data.join('\n'),
          id: this.#lastId,
        });
      }
      this.#reset();
      return;
    }
    if (line.startsWith(':')) return; // comment / keep-alive
    const colon = line.indexOf(':');
    const field = colon === -1 ? line : line.slice(0, colon);
    let value = colon === -1 ? '' : line.slice(colon + 1);
    if (value.startsWith(' ')) value = value.slice(1);
    switch (field) {
      case 'event':
        this.#type = value;
        break;
      case 'data':
        this.#data.push(value);
        this.#hasData = true;
        break;
      case 'id':
        if (!value.includes('\0')) this.#lastId = value;
        break;
      default: // `retry` and unknown fields are ignored: no auto-reconnect here.
    }
  }
}

/**
 * Read a fetch Response body as SSE, calling `onEvent` per event.
 * Resolves when the stream ends; rejects on network error or abort.
 * @param {Response} response
 * @param {(event: {type: string, data: string, id: string}) => void} onEvent
 */
export async function readSse(response, onEvent) {
  const parser = new SseParser(onEvent);
  if (!response.body || typeof response.body.getReader !== 'function') {
    parser.push(await response.text());
    parser.end();
    return;
  }
  const reader = response.body.getReader();
  const decoder = new TextDecoder('utf-8');
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    parser.push(decoder.decode(value, { stream: true }));
  }
  parser.push(decoder.decode());
  parser.end();
}
