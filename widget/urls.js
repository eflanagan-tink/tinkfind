// URL gate shared by the result list and the markdown renderer.

/**
 * Returns `raw` unchanged when it is an absolute http(s) URL without
 * whitespace or control characters, otherwise null. Never normalises: callers
 * compare the exact string the API delivered.
 */
export function safeHttpUrl(raw) {
  if (typeof raw !== 'string' || raw === '' || raw.length > 2048) return null;
  // eslint-disable-next-line no-control-regex
  if (/[\s\u0000-\u001f\u007f]/.test(raw)) return null;
  let parsed;
  try {
    parsed = new URL(raw);
  } catch {
    return null;
  }
  return parsed.protocol === 'http:' || parsed.protocol === 'https:' ? raw : null;
}
