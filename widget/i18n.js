// UI strings. Add a locale by adding a key here; every locale must define the
// same keys (checked by test/i18n.test.js). `{name}` placeholders are replaced
// by `t(locale, key, params)`; plural keys end in `.one` / `.other` (and
// `.zero` where the language needs it) and are chosen with Intl.PluralRules.

export const SUPPORTED_LOCALES = ['fr', 'en'];
export const DEFAULT_LOCALE = 'en';

export const STRINGS = {
  en: {
    'search.label': 'Search this site',
    'search.placeholder': 'Search this site',
    'search.submit': 'Search',
    'results.heading': 'Results',
    'results.count.zero': 'No results for "{query}"',
    'results.count.one': '{count} result for "{query}"',
    'results.count.other': '{count} results for "{query}"',
    'results.loading': 'Searching…',
    'results.more': 'Show more results',
    'results.moreLoading': 'Loading more results…',
    'results.rest': 'Other results',
    'results.error': 'The search is unavailable right now. Please try again in a moment.',
    'results.error.429': 'Too many searches in a short time. Please wait a moment and try again.',
    'results.error.403': 'Search is not available from this page.',
    'results.error.401': 'Search is not available from this page.',
    'results.moreError': 'More results could not be loaded.',
    'answer.heading': 'Summary',
    'answer.notice': 'AI-generated summary of the pages listed in the results. Check the sources before relying on it.',
    'answer.generating': 'Generating a summary…',
    'answer.ready': 'Summary ready.',
    'answer.sources': 'Sources',
    'answer.source': 'Source {marker}: {title}',
    'answer.degraded': 'No summary this time. Showing the plain search results.',
    'answer.error': 'The summary could not be loaded. The search results are still valid.',
    'answer.error.429': 'The summary is paused because of too many requests. The search results are still valid.',
    'error.reference': 'Reference: {id}',
  },
  fr: {
    'search.label': 'Rechercher dans ce site',
    'search.placeholder': 'Rechercher dans ce site',
    'search.submit': 'Rechercher',
    'results.heading': 'Résultats',
    'results.count.zero': 'Aucun résultat pour « {query} »',
    'results.count.one': '{count} résultat pour « {query} »',
    'results.count.other': '{count} résultats pour « {query} »',
    'results.loading': 'Recherche en cours…',
    'results.more': 'Afficher plus de résultats',
    'results.moreLoading': 'Chargement de résultats supplémentaires…',
    'results.rest': 'Autres résultats',
    'results.error': 'La recherche est indisponible pour le moment. Veuillez réessayer dans un instant.',
    'results.error.429': 'Trop de recherches en peu de temps. Veuillez patienter un instant et réessayer.',
    'results.error.403': 'La recherche n’est pas disponible depuis cette page.',
    'results.error.401': 'La recherche n’est pas disponible depuis cette page.',
    'results.moreError': 'Les résultats supplémentaires n’ont pas pu être chargés.',
    'answer.heading': 'Résumé',
    'answer.notice': 'Résumé généré par IA à partir des pages listées dans les résultats. Vérifiez les sources avant de vous y fier.',
    'answer.generating': 'Génération du résumé…',
    'answer.ready': 'Résumé prêt.',
    'answer.sources': 'Sources',
    'answer.source': 'Source {marker} : {title}',
    'answer.degraded': 'Pas de résumé cette fois. Voici les résultats de recherche simples.',
    'answer.error': 'Le résumé n’a pas pu être chargé. Les résultats de recherche restent valides.',
    'answer.error.429': 'Le résumé est suspendu en raison d’un trop grand nombre de requêtes. Les résultats de recherche restent valides.',
    'error.reference': 'Référence : {id}',
  },
};

/** `fr-CA` -> `fr`; anything unsupported -> DEFAULT_LOCALE. */
export function normaliseLocale(value) {
  const base = String(value ?? '').toLowerCase().split(/[-_]/)[0];
  return SUPPORTED_LOCALES.includes(base) ? base : DEFAULT_LOCALE;
}

function fill(template, params) {
  return template.replace(/\{(\w+)\}/g, (m, k) => (k in params ? String(params[k]) : m));
}

/** True when `key` has a string for `locale` (or English, which `t` falls back to). */
export function has(locale, key) {
  return key in (STRINGS[locale] ?? STRINGS[DEFAULT_LOCALE]) || key in STRINGS[DEFAULT_LOCALE];
}

/** Translate `key`; a missing key falls back to English, then to the key itself. */
export function t(locale, key, params = {}) {
  const table = STRINGS[locale] ?? STRINGS[DEFAULT_LOCALE];
  return fill(table[key] ?? STRINGS[DEFAULT_LOCALE][key] ?? key, params);
}

/** Pick `<base>.zero|one|other` for `count`. */
export function tPlural(locale, base, count, params = {}) {
  const table = STRINGS[locale] ?? STRINGS[DEFAULT_LOCALE];
  const category = count === 0 && `${base}.zero` in table ? 'zero' : new Intl.PluralRules(locale).select(count);
  const key = `${base}.${category}` in table ? `${base}.${category}` : `${base}.other`;
  return t(locale, key, { ...params, count });
}
