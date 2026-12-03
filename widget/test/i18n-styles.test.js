import test from 'node:test';
import assert from 'node:assert/strict';
import { STRINGS, SUPPORTED_LOCALES, has, normaliseLocale, t, tPlural } from '../i18n.js';
import * as styles from '../styles.js';

const { TOKENS } = styles;

test('every locale defines exactly the same keys', () => {
  const reference = Object.keys(STRINGS.en).sort();
  for (const locale of SUPPORTED_LOCALES) {
    assert.deepEqual(Object.keys(STRINGS[locale]).sort(), reference, locale);
  }
});

test('locale normalisation and plurals (French treats 0 as singular, we still show "Aucun")', () => {
  assert.equal(normaliseLocale('fr-CA'), 'fr');
  assert.equal(normaliseLocale('EN_us'), 'en');
  assert.equal(normaliseLocale('de'), 'en');
  assert.equal(normaliseLocale(''), 'en');
  assert.equal(tPlural('fr', 'results.count', 0, { query: 'x' }), 'Aucun résultat pour « x »');
  assert.equal(tPlural('fr', 'results.count', 1, { query: 'x' }), '1 résultat pour « x »');
  assert.equal(tPlural('fr', 'results.count', 2, { query: 'x' }), '2 résultats pour « x »');
  assert.equal(tPlural('en', 'results.count', 1, { query: 'x' }), '1 result for "x"');
  assert.equal(t('en', 'no.such.key'), 'no.such.key');
});

test('has() tells a translated key from a missing one, with the English fallback', () => {
  assert.equal(has('fr', 'results.error.429'), true);
  assert.equal(has('fr', 'results.error.500'), false);
  assert.equal(has('de', 'results.error.429'), true); // unsupported locale reads English
  assert.equal(has('en', 'answer.error.403'), false);
});

// Pairs (foreground token, background token, minimum ratio) the defaults must meet.
// styles.js carries no copy of this list: only this test needs it.
const CONTRAST_PAIRS = [
  ['--ai-search-color-fg', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-fg', '--ai-search-color-surface', 4.5],
  ['--ai-search-color-muted', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-muted', '--ai-search-color-surface', 4.5],
  ['--ai-search-color-accent', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-accent', '--ai-search-color-surface', 4.5],
  ['--ai-search-color-accent-fg', '--ai-search-color-accent', 4.5],
  ['--ai-search-color-warning-fg', '--ai-search-color-warning-bg', 4.5],
  ['--ai-search-color-error', '--ai-search-color-bg', 4.5],
  ['--ai-search-color-border', '--ai-search-color-bg', 3],
  ['--ai-search-color-focus', '--ai-search-color-bg', 3],
  ['--ai-search-color-focus', '--ai-search-color-surface', 3],
];

// WCAG 2.x relative luminance and contrast ratio.
function luminance(hex) {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}
const ratio = (a, b) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
};

test('default theme colours meet WCAG 2.2 AA contrast', () => {
  for (const [fg, bg, min] of CONTRAST_PAIRS) {
    const r = ratio(TOKENS[fg], TOKENS[bg]);
    assert.ok(r >= min, `${fg} on ${bg}: ${r.toFixed(2)} < ${min}`);
  }
});

test('contrast pairs name real tokens and styles.js no longer exports the list', () => {
  for (const [fg, bg] of CONTRAST_PAIRS) {
    assert.ok(fg in TOKENS && bg in TOKENS, `${fg} / ${bg}`);
  }
  assert.equal('CONTRAST_PAIRS' in styles, false);
});
