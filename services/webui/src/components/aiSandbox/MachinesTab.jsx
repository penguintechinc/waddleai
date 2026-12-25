import { useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { listMachines, retryUnlessClientError, revokeMachine } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import EnrollmentDialog from './EnrollmentDialog';
import Pager from './Pager';
import StatusText from './StatusText';
import Time from './Time';

/** Machines the caller can see. The API does not report the applied policy, so it is shown as Unknown. */
export default function MachinesTab({ isAdmin, organizationId }) {
  const queryClient = useQueryClient();
  const [page, setPage] = useState(1);
  const [status, setStatus] = useState('');
  const [enrolling, setEnrolling] = useState(false);
  const [revoking, setRevoking] = useState(null);
  const [busy, setBusy] = useState(false);
  const [revokeError, setRevokeError] = useState('');

  const query = useQuery({
    queryKey: ['ai-sandbox', 'machines', page, status],
    queryFn: () => listMachines({ page, limit: 20, status }),
    retry: retryUnlessClientError,
  });
  const machines = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;

  function changeStatus(value) {
    setStatus(value);
    setPage(1);
  }

  async function confirmRevoke() {
    setBusy(true);
    setRevokeError('');
    try {
      await revokeMachine(revoking.machine_id);
      setRevoking(null);
      queryClient.invalidateQueries({ queryKey: ['ai-sandbox'] });
    } catch (err) {
      setRevokeError(err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section aria-labelledby="ai-machines-heading" className="ai-tab-panel">
      <div className="ai-toolbar">
        <h2 id="ai-machines-heading" className="ai-section-title">Machines</h2>
        <div className="form-group">
          <label htmlFor="ai-machine-status">Status</label>
          <select id="ai-machine-status" value={status} onChange={(e) => changeStatus(e.target.value)}>
            <option value="">All</option>
            <option value="active">Active</option>
            <option value="stale">Stale</option>
            <option value="revoked">Revoked</option>
          </select>
        </div>
        <button type="button" className="btn-primary" onClick={() => setEnrolling(true)}>
          Create enrollment token
        </button>
      </div>

      {query.isPending ? <p role="status">Loading machines...</p> : null}
      {query.isError && !query.data ? (
        <div role="alert" className="alert-error">
          <p>Could not load machines.</p>
          <button type="button" className="btn-sm btn-secondary" onClick={() => query.refetch()}>Try again</button>
        </div>
      ) : null}
      {query.isError && query.data ? (
        <p role="alert" className="alert-error">Could not refresh the list. Showing the last loaded machines.</p>
      ) : null}
      {query.data && machines.length === 0 ? <p>No machines match this filter.</p> : null}

      {machines.length > 0 ? (
        <div className="admin-table-card">
          <table className="admin-table">
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Platform</th>
                <th scope="col">Status</th>
                <th scope="col">Last seen</th>
                <th scope="col">Applied policy</th>
                <th scope="col">Actions</th>
              </tr>
            </thead>
            <tbody>
              {machines.map((machine) => (
                <tr key={machine.machine_id}>
                  <td className="ai-wrap">{machine.name}</td>
                  <td className="ai-wrap">{machine.platform}</td>
                  <td><StatusText status={machine.status} /></td>
                  <td><Time value={machine.last_seen_at} /></td>
                  <td>Unknown</td>
                  <td>
                    {machine.status !== 'revoked' ? (
                      <button
                        type="button"
                        className="btn-sm btn-danger"
                        aria-label={`Revoke machine ${machine.name}`}
                        onClick={() => {
                          setRevokeError('');
                          setRevoking(machine);
                        }}
                      >
                        Revoke
                      </button>
                    ) : null}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : null}
      {pages > 1 ? <Pager page={page} pages={pages} onChange={setPage} /> : null}

      {enrolling ? (
        <EnrollmentDialog organizationId={isAdmin ? organizationId : undefined} onClose={() => setEnrolling(false)} />
      ) : null}

      {revoking ? (
        <ConfirmDialog
          title="Revoke machine?"
          confirmLabel="Revoke machine"
          busy={busy}
          error={revokeError}
          onConfirm={confirmRevoke}
          onCancel={() => setRevoking(null)}
        >
          <p>
            Revoke {revoking.name}? Running sandboxes stop at the machine at its next check-in.
          </p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
