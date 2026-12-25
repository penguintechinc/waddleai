import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { listMachines, listSandboxes, requestSandboxStop, retryUnlessClientError } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import Pager from './Pager';
import Time from './Time';

/** Sandboxes across machines. Machine names come from a separate machines read, and a revoked machine gets no Stop. */
export default function SandboxesTab() {
  const queryClient = useQueryClient();
  const [page, setPage] = useState(1);
  const [state, setState] = useState('');
  const [stopping, setStopping] = useState(null);
  const [busy, setBusy] = useState(false);
  const [stopError, setStopError] = useState('');

  const query = useQuery({
    queryKey: ['ai-sandbox', 'sandboxes', page, state],
    queryFn: () => listSandboxes({ page, limit: 20, state }),
    retry: retryUnlessClientError,
  });
  const index = useQuery({
    queryKey: ['ai-sandbox', 'machines-index'],
    queryFn: () => listMachines({ page: 1, limit: 1000 }),
    retry: retryUnlessClientError,
  });
  const machines = new Map((index.data?.data ?? []).map((m) => [m.machine_id, m]));
  const sandboxes = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;

  function changeState(value) {
    setState(value);
    setPage(1);
  }

  async function confirmStop() {
    setBusy(true);
    setStopError('');
    try {
      await requestSandboxStop(stopping.machine_id, stopping.sandbox_id);
      setStopping(null);
      queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'sandboxes'] });
    } catch (err) {
      setStopError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="ai-sandboxes-heading" className="ai-tab-panel">
      <div className="ai-toolbar">
        <h2 id="ai-sandboxes-heading" className="ai-section-title">Sandboxes</h2>
        <div className="form-group">
          <label htmlFor="ai-sandbox-state">State</label>
          <select id="ai-sandbox-state" value={state} onChange={(e) => changeState(e.target.value)}>
            <option value="">All</option>
            <option value="running">Running</option>
            <option value="stopped">Stopped</option>
          </select>
        </div>
      </div>

      {query.isPending ? <p role="status">Loading sandboxes...</p> : null}
      {query.isError && !query.data ? (
        <div role="alert" className="alert-error">
          <p>Could not load sandboxes.</p>
          <button type="button" className="btn-sm btn-secondary" onClick={() => query.refetch()}>Try again</button>
        </div>
      ) : null}
      {query.isError && query.data ? (
        <p role="alert" className="alert-error">Could not refresh the list. Showing the last loaded sandboxes.</p>
      ) : null}
      {stopError && !stopping ? <p role="alert" className="alert-error">{stopError}</p> : null}
      {query.data && sandboxes.length === 0 ? <p>No sandboxes match this filter.</p> : null}

      {sandboxes.length > 0 ? (
        <div className="admin-table-card">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">Sandbox</th>
                <th scope="col">Machine</th>
                <th scope="col">Agent</th>
                <th scope="col">State</th>
                <th scope="col">Started</th>
                <th scope="col">Action</th>
              </tr>
            </thead>
            <tbody>
              {sandboxes.map((sandbox) => {
                const machine = machines.get(sandbox.machine_id);
                const canStop = sandbox.state === 'running' && !sandbox.pending_stop && machine?.status !== 'revoked';
                return (
                  <tr key={sandbox.id}>
                    <td className="ai-wrap">{sandbox.sandbox_id}</td>
                    <td className="ai-wrap">{machine ? machine.name : 'Unknown machine'}</td>
                    <td className="ai-wrap">{sandbox.agent}</td>
                    <td>{sandbox.state}</td>
                    <td><Time value={sandbox.started_at} /></td>
                    <td>
                      {sandbox.pending_stop ? <span>Stopping at next check-in</span> : null}
                      {canStop ? (
                        <button
                          type="button"
                          className="btn-sm btn-danger"
                          aria-label={`Stop sandbox ${sandbox.sandbox_id}`}
                          onClick={() => {
                            setStopError('');
                            setStopping(sandbox);
                          }}
                        >
                          Stop
                        </button>
                      ) : null}
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : null}
      {pages > 1 ? <Pager page={page} pages={pages} onChange={setPage} /> : null}

      {stopping ? (
        <ConfirmDialog
          title={`Stop sandbox ${stopping.sandbox_id}?`}
          confirmLabel="Stop sandbox"
          busy={busy}
          error={stopError}
          onConfirm={confirmStop}
          onCancel={() => setStopping(null)}
        >
          <p>The sandbox stops at the machine&apos;s next check-in.</p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
