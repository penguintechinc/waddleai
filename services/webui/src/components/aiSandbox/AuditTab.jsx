import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listAudit, retryUnlessClientError } from '../../api/aiSandbox';
import Pager from './Pager';
import Time from './Time';
import { toApiTime } from './format';

const EMPTY_FILTERS = { machine_id: '', outcome: 'false', since: '', until: '' };

/** Audit search. Defaults to denied events. Filters apply only on Search, and a new search starts at page 1. */
export default function AuditTab() {
  const [draft, setDraft] = useState(EMPTY_FILTERS);
  const [applied, setApplied] = useState(null);
  const [page, setPage] = useState(1);
  const [formError, setFormError] = useState('');

  const query = useQuery({
    queryKey: ['ai-sandbox', 'audit', page, applied],
    queryFn: () => listAudit({ page, limit: 20, ...applied }),
    enabled: applied !== null,
    retry: retryUnlessClientError,
  });
  const rows = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;

  function search(event) {
    event.preventDefault();
    if (draft.since && draft.until && new Date(draft.since) >= new Date(draft.until)) {
      setFormError('Since must be earlier than Until.');
      return;
    }
    setFormError('');
    const params = {
      machine_id: draft.machine_id.trim() || undefined,
      allowed: draft.outcome === 'all' ? undefined : draft.outcome,
      since: toApiTime(draft.since),
      until: toApiTime(draft.until),
    };
    setPage(1);
    setApplied(params);
  }

  const update = (field) => (e) => setDraft({ ...draft, [field]: e.target.value });

  return (
    <section aria-labelledby="ai-audit-heading" className="ai-tab-panel">
      <h2 id="ai-audit-heading" className="ai-section-title">Audit log</h2>
      <form className="ai-filters" onSubmit={search}>
        <div className="form-group">
          <label htmlFor="ai-audit-machine">Machine ID</label>
          <input id="ai-audit-machine" value={draft.machine_id} onChange={update('machine_id')} />
        </div>
        <div className="form-group">
          <label htmlFor="ai-audit-outcome">Outcome</label>
          <select id="ai-audit-outcome" value={draft.outcome} onChange={update('outcome')}>
            <option value="false">Denied</option>
            <option value="true">Allowed</option>
            <option value="all">All</option>
          </select>
        </div>
        <div className="form-group">
          <label htmlFor="ai-audit-since">Since (local time)</label>
          <input id="ai-audit-since" type="datetime-local" value={draft.since} onChange={update('since')} />
        </div>
        <div className="form-group">
          <label htmlFor="ai-audit-until">Until (local time)</label>
          <input id="ai-audit-until" type="datetime-local" value={draft.until} onChange={update('until')} />
        </div>
        <button type="submit" className="btn-primary">Search audit</button>
      </form>
      {formError ? <p role="alert" className="alert-error">{formError}</p> : null}

      {applied === null ? <p className="ai-help">Choose filters and search.</p> : null}
      {query.isPending && applied !== null ? <p role="status">Searching...</p> : null}
      {query.isError && !query.data ? (
        <div role="alert" className="alert-error">
          <p>Could not load the audit log.</p>
          <button type="button" className="btn-sm btn-secondary" onClick={() => query.refetch()}>Try again</button>
        </div>
      ) : null}
      {query.isError && query.data ? (
        <p role="alert" className="alert-error">Could not refresh the results. Showing the last results.</p>
      ) : null}
      {query.data && rows.length === 0 ? <p>No audit events match these filters.</p> : null}

      {rows.length > 0 ? (
        <div className="admin-table-card">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">When</th>
                <th scope="col">Outcome</th>
                <th scope="col">Host</th>
                <th scope="col">Port</th>
                <th scope="col">Program</th>
                <th scope="col">Reason</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.id}>
                  <td><Time value={row.occurred_at} /></td>
                  <td>{row.allowed ? 'Allowed' : 'Denied'}</td>
                  <td className="ai-wrap">{row.host}</td>
                  <td>{row.port}</td>
                  <td className="ai-wrap">{row.binary_path}</td>
                  <td className="ai-wrap">{row.reason}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {pages > 1 ? <Pager page={page} pages={pages} onChange={setPage} /> : null}
    </section>
  );
}
