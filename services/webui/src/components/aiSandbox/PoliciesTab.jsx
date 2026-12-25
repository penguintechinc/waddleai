import { useEffect, useRef, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { listPolicies, retryUnlessClientError } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import LoadFailure from './LoadFailure';
import Pager from './Pager';
import PolicyEditor from './PolicyEditor';
import PolicyPreview from './PolicyPreview';
import usePageClamp from './usePageClamp';

// Nothing selected, each new draft (its own sequence number) and each saved policy get distinct keys,
// so opening a draft is never a no-op and a late reply for one draft cannot land in another.
const keyOf = (selection) => {
  if (!selection) return 'none';
  return selection.policy ? `p${selection.policy.id}` : `new${selection.seq}`;
};

/** Policy list, editor and effective-policy preview. Switching away from a dirty draft asks first. */
export default function PoliciesTab({ isAdmin, ownOrgId, onDirtyChange, promptOpen = false }) {
  const [page, setPage] = useState(1);
  const [selection, setSelection] = useState(null);
  const [dirty, setDirty] = useState(false);
  const [pending, setPending] = useState(null);
  const [version, setVersion] = useState(0);
  const draftSeq = useRef(0);

  const query = useQuery({
    queryKey: ['ai-sandbox', 'policies', page],
    queryFn: () => listPolicies({ page, limit: 20 }),
    retry: retryUnlessClientError,
  });
  const policies = query.data?.data ?? [];
  const pages = query.data?.meta?.pagination?.pages ?? 1;
  usePageClamp(page, pages, query.isSuccess, setPage);

  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  useEffect(() => () => onDirtyChange?.(false), [onDirtyChange]);

  /**
   * Selecting the policy already open changes nothing, so an unsaved draft keeps its guard. While a
   * discard prompt is showing, a later request (for example a reply that arrives late) is ignored, so
   * the page never has two prompts open.
   */
  function choose(target) {
    if (promptOpen || pending) return;
    if (keyOf(target) === keyOf(selection)) return;
    if (dirty) {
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

  const newPolicy = () => {
    draftSeq.current += 1;
    choose({ policy: null, seq: draftSeq.current });
  };
  const editorKey = keyOf(selection);

  return (
    <section aria-labelledby="ai-policies-heading" className="ai-tab-panel">
      <h2 id="ai-policies-heading" className="ai-section-title">Policies</h2>
      <p className="ai-help">
        Policies are layered: a global policy applies to everyone, and an organization or team policy can only tighten it.
      </p>

      {query.isPending ? <p role="status">Loading policies...</p> : null}
      {query.isError ? (
        <LoadFailure error={query.error} what="policies" hasData={Boolean(query.data)} onRetry={() => query.refetch()} />
      ) : null}
      {query.isSuccess && policies.length === 0 ? <p>No policies yet.</p> : null}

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
          key={editorKey}
          policy={selection.policy}
          isAdmin={isAdmin}
          ownOrgId={ownOrgId}
          onDirtyChange={setDirty}
          onOpen={(found) => choose({ policy: found })}
          onSaved={(row) => {
            // A slow save must not move the user back to the scope it was saved from.
            setSelection((current) => (keyOf(current) === editorKey ? { policy: row } : current));
            setVersion((v) => v + 1);
          }}
          onDeleted={() => {
            setDirty(false);
            setSelection(null);
            setVersion((v) => v + 1);
          }}
        />
      ) : (
        <p className="ai-help">Select a policy to edit it, or create a new one.</p>
      )}

      <PolicyPreview isAdmin={isAdmin} version={version} />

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
