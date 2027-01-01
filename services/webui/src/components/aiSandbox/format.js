// Time and text helpers for the AI sandbox page. Times from the API are naive UTC unless they
// carry an offset, so a naive value is read as UTC before it is shown in the viewer's zone.

const OFFSET = /(?:[zZ]|[+-]\d{2}:?\d{2})$/;

/** Parse an API timestamp. Microseconds are trimmed to milliseconds, which Date understands. */
export function parseServerTime(value) {
  if (!value) return null;
  const text = String(value).replace(/(\.\d{3})\d+/, '$1');
  const withZone = OFFSET.test(text) ? text : `${text}Z`;
  const date = new Date(withZone);
  return Number.isNaN(date.getTime()) ? null : date;
}

/** Local time for display, or an em dash when the value is missing or unreadable. */
export function formatLocal(value) {
  const date = parseServerTime(value);
  return date ? date.toLocaleString() : '\u2014';
}

/** The same instant in UTC, for the tooltip and the "UTC" line. */
export function formatUtc(value) {
  const date = parseServerTime(value);
  return date ? `${date.toISOString().replace('T', ' ').slice(0, 19)} UTC` : '\u2014';
}

/** Convert a datetime-local value (local wall time) to an absolute ISO string for the API. */
export function toApiTime(localValue) {
  if (!localValue) return undefined;
  const date = new Date(localValue);
  return Number.isNaN(date.getTime()) ? undefined : date.toISOString();
}

export const MACHINE_STATUS_LABELS = { active: 'Active', stale: 'Stale', revoked: 'Revoked' };

/** Pretty-print a policy document. Untrusted values are only ever shown through this text form. */
export function prettyJson(value) {
  return JSON.stringify(value ?? {}, null, 2);
}

/** Parse the editor text. Returns ``{ value }`` or ``{ error }`` so the caller never sends bad JSON. */
export function parseDocument(text) {
  try {
    const value = JSON.parse(text);
    if (value === null || typeof value !== 'object' || Array.isArray(value)) {
      return { error: 'The policy document must be a JSON object.' };
    }
    return { value };
  } catch {
    return { error: 'The policy document is not valid JSON. Fix it before saving.' };
  }
}

/** Ids typed into the page are plain digits only: "1,200" and "12abc" are refused before a request. */
export const isId = (value) => /^\d+$/.test(String(value ?? '').trim());

/** The message for an error, with the API's ``field`` named when it gave one. */
export function errorText(err) {
  if (!err) return '';
  return err.field ? `${err.message} Field: ${err.field}` : err.message;
}
