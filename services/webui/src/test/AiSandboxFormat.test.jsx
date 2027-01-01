import { describe, it, expect } from 'vitest';
import { formatLocal, formatUtc, parseDocument, parseServerTime, prettyJson, toApiTime } from '../components/aiSandbox/format';

describe('AI sandbox formatting', () => {
  it('reads naive API times as UTC and keeps explicit offsets', () => {
    expect(parseServerTime('2026-12-25T10:00:00').toISOString()).toBe('2026-12-25T10:00:00.000Z');
    expect(parseServerTime('2026-12-25T10:00:00.123456').toISOString()).toBe('2026-12-25T10:00:00.123Z');
    expect(parseServerTime('2026-12-25T10:00:00+02:00').toISOString()).toBe('2026-12-25T08:00:00.000Z');
    expect(parseServerTime('2026-12-25T10:00:00-0130').toISOString()).toBe('2026-12-25T11:30:00.000Z');
  });

  it('returns null for missing or unreadable times and dashes in their place', () => {
    expect(parseServerTime(null)).toBeNull();
    expect(parseServerTime('not a time')).toBeNull();
    expect(formatLocal(undefined)).toBe('\u2014');
    expect(formatUtc('nope')).toBe('\u2014');
  });

  it('formats UTC text and converts datetime-local values to ISO', () => {
    expect(formatUtc('2026-12-25T10:00:00')).toBe('2026-12-25 10:00:00 UTC');
    expect(formatLocal('2026-12-25T10:00:00')).toEqual(expect.any(String));
    expect(toApiTime('')).toBeUndefined();
    expect(toApiTime('garbage')).toBeUndefined();
    expect(toApiTime('2026-12-25T10:00')).toBe(new Date('2026-12-25T10:00').toISOString());
  });

  it('parses the policy editor text and rejects non-objects', () => {
    expect(parseDocument('{"version": 1}')).toEqual({ value: { version: 1 } });
    expect(parseDocument('{"version": 1,')).toEqual({ error: expect.stringMatching(/not valid JSON/) });
    expect(parseDocument('[1]')).toEqual({ error: 'The policy document must be a JSON object.' });
    expect(parseDocument('null')).toEqual({ error: 'The policy document must be a JSON object.' });
  });

  it('pretty-prints documents, with an empty object for missing ones', () => {
    expect(prettyJson({ version: 1 })).toBe('{\n  "version": 1\n}');
    expect(prettyJson(null)).toBe('{}');
  });
});
