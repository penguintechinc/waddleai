import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { listAllMachines, listSandboxes, machineIndexKey, requestSandboxStop, retryUnlessClientError } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import LoadFailure from './LoadFailure';
import Pager from './Pager';
import Time from './Time';
import usePageClamp from './usePageClamp';

const STOP_CONFLICT = 'This sandbox is no longer running, or its machine was revoked. The list has been refreshed.';

/** Sandboxes across machines. Machine names come from a separate read. Stop needs a known, non-revoked machine. */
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
    queryKey: machineIndexKey,
    queryFn: listAllMachines,
    retry: retryUnlessClientError,
  });
  const machines = new Map((index.data ?? []).map((m) => [m.machine_id, m]));
  const sandboxes = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;
  usePageClamp(page, pages, query.isSuccess, setPage);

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
      setStopping(null);
      setStopError(err.status === 409 ? STOP_CONFLICT : err.message);
      if (err.status === 409) queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'sandboxes'] });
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
      {query.isError ? (
        <LoadFailure error={query.error} what="sandboxes" hasData={Boolean(query.data)} onRetry={() => query.refetch()} />
      ) : null}
      {index.isError ? (
        <p role="alert" className="alert-error">Machine names could not be loaded. Stop is unavailable until they are.</p>
      ) : null}
      {stopError ? <p role="alert" className="alert-error">{stopError}</p> : null}
      {query.isSuccess && sandboxes.length === 0 ? <p>No sandboxes match this filter.</p> : null}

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
                const machineName = machine ? machine.name : (index.isSuccess ? 'Unknown machine' : 'Name unavailable');
                const canStop = sandbox.state === 'running' && !sandbox.pending_stop
                  && machine !== undefined && machine.status !== 'revoked' && Boolean(machine.status);
                return (
                  <tr key={sandbox.id}>
                    <td className="ai-wrap">{sandbox.sandbox_id}</td>
                    <td className="ai-wrap">{machineName}</td>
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
          onConfirm={confirmStop}
          onCancel={() => setStopping(null)}
        >
          <p>The sandbox stops at the machine&apos;s next check-in.</p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
