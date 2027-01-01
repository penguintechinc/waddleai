import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listPolicyRevisions, retryUnlessClientError } from '../../api/aiSandbox';
import LoadFailure from './LoadFailure';
import Pager from './Pager';
import Time from './Time';
import usePageClamp from './usePageClamp';

/** History for one policy, paged. A 404 here means no revisions yet, not a missing feature. */
export default function PolicyRevisions({ policyId, onUse }) {
  const [page, setPage] = useState(1);
  const query = useQuery({
    queryKey: ['ai-sandbox', 'revisions', policyId, page],
    queryFn: async () => {
      try {
        return await listPolicyRevisions(policyId, { page, limit: 20 });
      } catch (err) {
        if (err.status === 404) return { data: [], meta: { pagination: { pages: 1 } } };
        throw err;
      }
    },
    retry: retryUnlessClientError,
  });
  const rows = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;
  usePageClamp(page, pages, query.isSuccess, setPage);

  return (
    <section aria-labelledby={`ai-history-${policyId}`} className="ai-history">
      <h4 id={`ai-history-${policyId}`}>History</h4>
      {query.isPending ? <p role="status">Loading revisions...</p> : null}
      {query.isError ? (
        <LoadFailure error={query.error} what="the revision history" hasData={Boolean(query.data)} onRetry={() => query.refetch()} />
      ) : null}
      {query.isSuccess && rows.length === 0 ? <p>No revisions yet.</p> : null}
      {rows.length > 0 ? (
        <ol className="ai-revisions">
          {rows.map((rev) => (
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
      {pages > 1 ? <Pager page={page} pages={pages} onChange={setPage} /> : null}
    </section>
  );
}
