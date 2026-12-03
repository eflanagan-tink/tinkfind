// Mock backend for demos and manual tests: a fetch-compatible function that
// answers `${endpoint}/search` and `${endpoint}/answer` (SSE) with canned data,
// so the widget runs with no server.  Not used by ai-search.js itself:
//   el.fetchImpl = createMockFetch();
//
// The query picks the scenario (case-insensitive substring):
//   "degraded" / "panne"  -> the LLM is down: plain results, `degraded: true`
//   "error" / "erreur"    -> the stream fails after the first sentence
//   "empty" / "aucun"     -> no results
//   "limit" / "limite"    -> HTTP 429 on /answer (results still load)
//   "inject"              -> hostile summary: the widget must neutralise it
//   anything else         -> normal answer with citations

const SITE = 'https://www.example.com';

const DOCS = {
  en: [
    { id: '101:en', path: '/en/tickets/change', title: 'Change or cancel a ticket', snippet: 'You can change your ticket up to 24 hours before departure. Fees depend on your fare type.', type: 'page' },
    { id: '102:en', path: '/en/tickets/refunds', title: 'Refunds and credits', snippet: 'Refundable fares are returned to the original payment method within 10 business days.', type: 'page' },
    { id: '103:en', path: '/en/travel/baggage', title: 'Baggage allowance', snippet: 'Each passenger may bring two carry-on items and two checked bags at no extra cost.', type: 'page' },
    { id: '104:en', path: '/en/help/accessibility', title: 'Accessible travel', snippet: 'Request assistance at least 48 hours before departure for boarding help and priority seating.', type: 'page' },
    { id: '105:en', path: '/en/news/schedule-update', title: 'Schedule update for the winter season', snippet: 'Some departures are adjusted from December. Check your itinerary before you travel.', type: 'news' },
  ],
  fr: [
    { id: '101:fr', path: '/fr/billets/changer', title: 'Changer ou annuler un billet', snippet: 'Vous pouvez changer votre billet jusqu’à 24 heures avant le départ. Les frais dépendent de votre type de tarif.', type: 'page' },
    { id: '102:fr', path: '/fr/billets/remboursements', title: 'Remboursements et crédits', snippet: 'Les tarifs remboursables sont remis au mode de paiement d’origine en 10 jours ouvrables.', type: 'page' },
    { id: '103:fr', path: '/fr/voyage/bagages', title: 'Franchise de bagages', snippet: 'Chaque passager peut apporter deux articles de cabine et deux bagages enregistrés sans frais.', type: 'page' },
    { id: '104:fr', path: '/fr/aide/accessibilite', title: 'Voyager avec un besoin d’accessibilité', snippet: 'Demandez de l’aide au moins 48 heures avant le départ pour l’embarquement et les places prioritaires.', type: 'page' },
    { id: '105:fr', path: '/fr/nouvelles/horaire-hiver', title: 'Mise à jour de l’horaire d’hiver', snippet: 'Certains départs sont modifiés dès décembre. Vérifiez votre itinéraire avant de voyager.', type: 'news' },
  ],
};

const SUMMARY = {
  en: [
    'You can **change your ticket** up to 24 hours before departure [1]. ',
    'Fees depend on your fare type, and refundable fares go back to the original payment method within 10 business days [2].\n\n',
    'Things to know:\n\n',
    '- Each passenger may bring two carry-on items and two checked bags [3]\n',
    '- Assistance must be requested *at least 48 hours* ahead [4]\n\n',
    'See the schedule news for winter changes [5].',
  ],
  fr: [
    'Vous pouvez **changer votre billet** jusqu’à 24 heures avant le départ [1]. ',
    'Les frais dépendent de votre type de tarif, et les tarifs remboursables sont remis au mode de paiement d’origine en 10 jours ouvrables [2].\n\n',
    'À savoir :\n\n',
    '- Chaque passager peut apporter deux articles de cabine et deux bagages enregistrés [3]\n',
    '- L’aide doit être demandée *au moins 48 heures* à l’avance [4]\n\n',
    'Consultez les nouvelles pour les changements d’horaire d’hiver [5].',
  ],
};

const GROUPS = {
  en: [
    { title: 'Tickets and refunds', ids: [0, 1] },
    { title: 'Before you travel', ids: [2, 3, 4] },
  ],
  fr: [
    { title: 'Billets et remboursements', ids: [0, 1] },
    { title: 'Avant de voyager', ids: [2, 3, 4] },
  ],
};

const HOSTILE =
  'Here is **your answer** [1]. [Click here](https://evil.example/phish) or [this one](javascript:alert(1)) ' +
  'or [data](data:text/html,<script>alert(1)</script>). ![tracker](https://evil.example/pixel.png) ' +
  '<img src=x onerror=alert(1)> <script>alert(2)</script> [good link](' + SITE + '/en/tickets/change) [9]\n\n' +
  '- <b>raw html is text</b>\n- `code <i>stays</i> text`';

const hitsFor = (locale) =>
  (DOCS[locale] ?? DOCS.en).map((d, i) => ({
    id: d.id, url: SITE + d.path, title: d.title, snippet: d.snippet, type: d.type, locale,
    score: Math.max(0.2, 0.95 - i * 0.12),
  }));

const sleep = (ms, signal) =>
  new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new DOMException('Aborted', 'AbortError'));
    const timer = setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => {
      clearTimeout(timer);
      reject(new DOMException('Aborted', 'AbortError'));
    }, { once: true });
  });

const json = (status, body, type = 'application/json') =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': type } });

const problem = (status, slug, title) =>
  json(status, { type: `urn:tink:ai-search:problem:${slug}`, title, status, request_id: 'mock-0001' }, 'application/problem+json');

const sse = (event, data) => `event: ${event}\ndata: ${JSON.stringify(data)}\n\n`;

/**
 * @param {{latency?: number, tokenDelay?: number, chunkSize?: number}} [options]
 *   latency: ms before a response; tokenDelay: ms between summary fragments;
 *   chunkSize: bytes per network chunk, small on purpose to exercise the
 *   parser's chunk-boundary handling.
 */
export function createMockFetch({ latency = 250, tokenDelay = 140, chunkSize = 23 } = {}) {
  return async function mockFetch(url, init = {}) {
    const signal = init.signal;
    const path = new URL(url, 'http://mock.invalid').pathname;
    const req = JSON.parse(init.body ?? '{}');
    const locale = req.locale === 'fr' ? 'fr' : 'en';
    const q = String(req.query ?? '').toLowerCase();
    const has = (...words) => words.some((w) => q.includes(w));
    await sleep(latency, signal);

    const hits = has('empty', 'aucun') ? [] : hitsFor(locale).slice(0, req.limit ?? 10);

    if (path.endsWith('/search')) return json(200, { hits, next_cursor: null });

    if (!path.endsWith('/answer')) return problem(404, 'not-found', 'Not found');
    if (has('limit', 'limite')) return problem(429, 'rate-limited', 'Too many requests');

    const encoder = new TextEncoder();
    const events = [];
    const degraded = has('degraded', 'panne');
    events.push(sse('results', { degraded, hits }));
    const delays = [0];

    if (degraded) {
      events.push(sse('done', { degraded: true, reason: 'llm_unavailable' }));
      delays.push(0);
    } else if (has('inject')) {
      events.push(': keepalive\n\n');
      delays.push(0);
      events.push(sse('summary.delta', { text: HOSTILE }));
      delays.push(tokenDelay);
      events.push(sse('citation', { marker: 1, id: hits[0].id, url: hits[0].url, title: hits[0].title }));
      delays.push(0);
      events.push(sse('done', { degraded: false, reason: null }));
      delays.push(0);
    } else if (hits.length) {
      GROUPS[locale].forEach((g, i) => {
        events.push(sse('group', { position: i + 1, title: g.title, hit_ids: g.ids.map((n) => hits[n].id) }));
        delays.push(0);
      });
      const failAfter = has('error', 'erreur') ? 1 : Infinity;
      SUMMARY[locale].forEach((text, i) => {
        if (i >= failAfter) return;
        // Split inside words and markers to prove concatenation works.
        const cut = Math.floor(text.length / 2);
        for (const part of [text.slice(0, cut), text.slice(cut)]) {
          events.push(sse('summary.delta', { text: part }));
          delays.push(tokenDelay);
        }
        const marker = [...text.matchAll(/\[(\d)\]/g)].map((m) => Number(m[1]));
        for (const n of marker) {
          // Citations may arrive after the delta that contains the marker.
          const h = hits[n - 1];
          events.push(sse('citation', { marker: n, id: h.id, url: h.url, title: h.title }));
          delays.push(40);
        }
      });
      if (failAfter !== Infinity) {
        events.push(sse('error', { type: 'urn:tink:ai-search:problem:internal-error', title: 'Internal error', status: 500, request_id: 'mock-0002' }));
      } else {
        events.push(sse('done', { degraded: false, reason: null }));
      }
      delays.push(0);
    } else {
      events.push(sse('done', { degraded: false, reason: null }));
      delays.push(0);
    }

    // Re-chunk the wire bytes at arbitrary boundaries (also inside multi-byte
    // characters). A query containing "crlf" switches to CRLF line endings.
    const crlf = has('crlf');
    const body = new ReadableStream({
      async start(controller) {
        try {
          for (let i = 0; i < events.length; i++) {
            await sleep(delays[i], signal);
            const wire = encoder.encode(crlf ? events[i].replace(/\n/g, '\r\n') : events[i]);
            for (let at = 0; at < wire.length; at += chunkSize) controller.enqueue(wire.slice(at, at + chunkSize));
          }
          controller.close();
        } catch (e) {
          controller.error(e);
        }
      },
    });
    return new Response(body, {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache, no-transform', 'X-Accel-Buffering': 'no' },
    });
  };
}
