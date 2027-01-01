import { formatLocal, formatUtc, parseServerTime } from './format';

/** A timestamp in local time, with the UTC value written beside it so keyboard and screen reader users get it too. */
export default function Time({ value }) {
  const date = parseServerTime(value);
  const utc = formatUtc(value);
  return (
    <span className="ai-time">
      <time dateTime={date ? date.toISOString() : undefined} title={utc}>{formatLocal(value)}</time>
      {date ? <span className="ai-utc"> ({utc})</span> : null}
    </span>
  );
}
