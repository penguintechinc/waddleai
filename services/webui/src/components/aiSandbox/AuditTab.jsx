import { useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listAllMachines, listAudit, machineIndexKey, retryUnlessClientError } from '../../api/aiSandbox';
import LoadFailure from './LoadFailure';
import Pager from './Pager';
import Time from './Time';
import usePageClamp from './usePageClamp';
import { errorText, toApiTime } from './format';

const EMPTY_FILTERS = { machine_id: '', outcome: 'false', since: '', until: '' };

function paramsFor(filters) {
  return {
    machine_id: filters.machine_id || undefined,
    allowed: filters.outcome === 'all' ? undefined : filters.outcome,
    since: toApiTime(filters.since),
    until: toApiTime(filters.until),
  };
}

/**
 * Audit search. Opens on denied connections. Search applies the filters and goes to page 1; pressing it
 * again with the same filters reloads that page.
 */
export default function AuditTab() {
  const [draft, setDraft] = useState(EMPTY_FILTERS);
  const [applied, setApplied] = useState(() => paramsFor(EMPTY_FILTERS));
  const [page, setPage] = useState(1);
  const [formError, setFormError] = useState('');

  const query = useQuery({
    queryKey: ['ai-sandbox', 'audit', page, applied],
    queryFn: () => listAudit({ page, limit: 20, ...applied }),
    retry: retryUnlessClientError,
  });
  const machines = useQuery({
    queryKey: machineIndexKey,
    queryFn: listAllMachines,
    retry: retryUnlessClientError,
  });
  const names = new Map((machines.data ?? []).map((m) => [m.machine_id, m.name]));
  const rows = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;
  usePageClamp(page, pages, query.isSuccess, setPage);

  function search(event) {
    event.preventDefault();
    if (draft.since && draft.until && new Date(draft.since) >= new Date(draft.until)) {
      setFormError('Since must be earlier than Until.');
      return;
    }
    setFormError('');
    const params = paramsFor(draft);
    if (JSON.stringify(params) === JSON.stringify(applied)) {
      // Same filters: reload the first page. Off page 1, moving there fetches it.
      if (page === 1) query.refetch();
      else setPage(1);
      return;
    }
    setPage(1);
    setApplied(params);
  }

  const update = (field) => (e) => setDraft({ ...draft, [field]: e.target.value });

  return (
    <section aria-labelledby="ai-audit-heading" className="ai-tab-panel">
      <h2 id="ai-audit-heading" className="ai-section-title">Audit log</h2>
      <form className="ai-filters" onSubmit={search}>
        <div className="form-group">
          <label htmlFor="ai-audit-machine">Machine</label>
          <select id="ai-audit-machine" value={draft.machine_id} onChange={update('machine_id')}>
            <option value="">All machines</option>
            {(machines.data ?? []).map((m) => (
              <option key={m.machine_id} value={m.machine_id}>{m.name}</option>
            ))}
          </select>
          {machines.isError ? <p role="alert" className="alert-error">Machine names could not be loaded.</p> : null}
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

      {query.isPending ? <p role="status">Searching...</p> : null}
      {query.isError && query.error.status === 400 ? (
        <p role="alert" className="alert-error">{errorText(query.error)}</p>
      ) : null}
      {query.isError && query.error.status !== 400 ? (
        <LoadFailure error={query.error} what="the audit results" hasData={Boolean(query.data)} onRetry={() => query.refetch()} />
      ) : null}
      {query.isSuccess && rows.length === 0 ? <p>No audit events match these filters.</p> : null}

      {rows.length > 0 ? (
        <div className="admin-table-card">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">When</th>
                <th scope="col">Outcome</th>
                <th scope="col">Machine</th>
                <th scope="col">Sandbox</th>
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
                  <td className="ai-wrap">{names.get(row.machine_id) ?? 'Unknown machine'}</td>
                  <td className="ai-wrap">{row.sandbox_id}</td>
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
