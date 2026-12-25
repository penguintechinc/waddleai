import { useEffect, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listPolicies, retryUnlessClientError } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import Pager from './Pager';
import PolicyEditor from './PolicyEditor';
import PolicyPreview from './PolicyPreview';

const keyOf = (selection) => (selection?.policy ? `p${selection.policy.id}` : 'new');

/** Policy list, editor and effective-policy preview. Switching away from a dirty draft asks first. */
export default function PoliciesTab({ isAdmin, onDirtyChange }) {
  const [page, setPage] = useState(1);
  const [selection, setSelection] = useState(null);
  const [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState(null);

  const query = useQuery({
    queryKey: ['ai-sandbox', 'policies', page],
    queryFn: () => listPolicies({ page, limit: 20 }),
    retry: retryUnlessClientError,
  });
  const policies = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;

  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  function choose(target) {
    if (dirty && keyOf(target) !== keyOf(selection)) {
      setPending(target);
      return;
    }
    setDirty(false);
    setSelection(target);
  }

  function discardAndSwitch() {
    const target = pending;
    setPending(null);
    setDirty(false);
    setSelection(target);
  }

  const newPolicy = () => choose({ policy: null });

  return (
    <section aria-labelledby="ai-policies-heading" className="ai-tab-panel">
      <h2 id="ai-policies-heading" className="ai-section-title">Policies</h2>
      <p className="ai-help">
        Policies are layered: a global policy applies to everyone, and an organization or team policy can only tighten it.
      </p>

      {query.isPending ? <p role="status">Loading policies...</p> : null}
      {query.isError && !query.data ? (
        <div role="alert" className="alert-error">
          <p>Could not load policies.</p>
          <button type="button" className="btn-sm btn-secondary" onClick={() => query.refetch()}>Try again</button>
        </div>
      ) : null}
      {query.isError && query.data ? (
        <p role="alert" className="alert-error">Could not refresh the list. Showing the last loaded policies.</p>
      ) : null}
      {query.data && policies.length === 0 ? <p>No policies yet.</p> : null}

      {policies.length > 0 ? (
        <ul className="ai-scope-list" aria-label="Policies by scope">
          {policies.map((policy) => (
            <li key={policy.id}>
              <button
                type="button"
                className="btn-sm btn-secondary"
                aria-pressed={selection?.policy?.id === policy.id}
                onClick={() => choose({ policy })}
              >
                {policy.scope_key}
              </button>
            </li>
          ))}
        </ul>
      ) : null}
      {pages > 1 ? <Pager page={page} pages={pages} onChange={setPage} /> : null}

      <div className="ai-actions">
        <button type="button" className="btn-primary" onClick={newPolicy}>New policy</button>
      </div>

      {selection ? (
        <PolicyEditor
          key={keyOf(selection)}
          policy={selection.policy}
          isAdmin={isAdmin}
          onDirtyChange={setDirty}
          onSaved={(row) => setSelection({ policy: row })}
          onDeleted={() => {
            setDirty(false);
            setSelection(null);
          }}
        />
      ) : (
        <p className="ai-help">Select a policy to edit it, or create a new one.</p>
      )}

      <PolicyPreview isAdmin={isAdmin} />

      {pending ? (
        <ConfirmDialog
          title="Discard unsaved changes?"
          confirmLabel="Discard changes"
          cancelLabel="Keep editing"
          onConfirm={discardAndSwitch}
          onCancel={() => setPending(null)}
        >
          <p>Your draft has changes that have not been saved.</p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
