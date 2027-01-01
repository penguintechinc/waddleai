/**
 * A failed read. Without data it replaces the list; with data it is a banner above the last loaded rows.
 * A 403 is final, so it names the permission problem and offers no retry.
 */
export default function LoadFailure({ error, what, hasData = false, onRetry }) {
  if (error?.status === 403) {
    return <p role="alert" className="alert-error">You do not have permission to view {what}.</p>;
  }
  const message = hasData ? `Could not refresh ${what}. Showing the last loaded data.` : `Could not load ${what}.`;
  return (
    <div role="alert" className="alert-error">
      <p>{message}</p>
      <button type="button" className="btn-sm btn-secondary" onClick={onRetry}>Try again</button>
    </div>
  );
}
