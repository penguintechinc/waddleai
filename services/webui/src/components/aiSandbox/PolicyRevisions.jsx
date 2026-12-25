import { useQuery } from '@tanstack/react-query';
import { listPolicyRevisions, retryUnlessClientError } from '../../api/aiSandbox';
import Time from './Time';

/** History for one policy. A 404 here means no revisions yet, not a missing feature. */
export default function PolicyRevisions({ policyId, onUse }) {
  const query = useQuery({
    queryKey: ['ai-sandbox', 'revisions', policyId],
    queryFn: async () => {
      try {
        return await listPolicyRevisions(policyId);
      } catch (err) {
        if (err.status === 404) return { data: [] };
        throw err;
      }
    },
    retry: retryUnlessClientError,
  });

  return (
    <section aria-labelledby={`ai-history-${policyId}`} className="ai-history">
      <h4 id={`ai-history-${policyId}`}>History</h4>
      {query.isPending ? <p role="status">Loading revisions...</p> : null}
      {query.isError ? (
        <div role="alert" className="alert-error">
          <p>Could not load the revision history.</p>
          <button type="button" className="btn-sm btn-secondary" onClick={() => query.refetch()}>Try again</button>
        </div>
      ) : null}
      {query.data && query.data.data.length === 0 ? <p>No revisions yet.</p> : null}
      {query.data && query.data.data.length > 0 ? (
        <ol className="ai-revisions">
          {query.data.data.map((rev) => (
            <li key={rev.id}>
              <span>Revision {rev.revision}</span>{' '}
              <Time value={rev.created_at} />
              {rev.deleted ? <span> (deleted)</span> : null}
              {rev.document ? (
                <button type="button" className="btn-sm btn-secondary" onClick={() => onUse(rev.document)}>
                  Use this version
                </button>
              ) : null}
            </li>
          ))}
        </ol>
      ) : null}
    </section>
  );
}
