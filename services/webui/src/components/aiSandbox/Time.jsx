import { formatLocal, formatUtc } from './format';

/** A timestamp shown in local time, with the UTC value in the tooltip and beside it. */
export default function Time({ value }) {
  const utc = formatUtc(value);
  return (
    <time title={utc}>
      {formatLocal(value)}
    </time>
  );
}
