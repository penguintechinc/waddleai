import { useEffect, useId, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { deletePolicy, findPolicyByScope, savePolicy } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import PolicyRevisions from './PolicyRevisions';
import { errorText, isId, parseDocument, prettyJson } from './format';

const DEFAULT_DOCUMENT = { version: 1 };

/** The scope key the API derives for a new policy: global, org:<id> or team:<id>. */
function scopeKeyFor(scopeType, orgId, teamId) {
  if (scopeType === 'global') return 'global';
  // Number() drops leading zeros, so "01" names the same organisation as the stored "org:1".
  if (scopeType === 'org') return `org:${Number(orgId)}`;
  return `team:${Number(teamId)}`;
}

/**
 * Editor for one policy, or for a new one when ``policy`` is null. The draft lives in state only, and
 * a failed save, a conflict or a deleted policy never clears it.
 */
export default function PolicyEditor({ policy, isAdmin, ownOrgId, onDirtyChange, onSaved, onDeleted, onOpen }) {
  const queryClient = useQueryClient();
  const ids = useId();
  const isNew = !policy;
  const readOnly = !isNew && policy.scope_key === 'global' && !isAdmin;
  const initialText = prettyJson(policy ? policy.document : DEFAULT_DOCUMENT);

  const [text, setText] = useState(initialText);
  const [baseline, setBaseline] = useState(initialText);
  const [scopeType, setScopeType] = useState(isAdmin ? 'global' : 'org');
  const [orgInput, setOrgInput] = useState('');
  const [teamInput, setTeamInput] = useState('');
  const [idErrors, setIdErrors] = useState({});
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState('');
  const [conflict, setConflict] = useState(null);
  const [baseRevision, setBaseRevision] = useState(policy?.revision);
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const [pendingVersion, setPendingVersion] = useState(null);
  // A recreated policy (deleted, then created again under the same scope) has a new id. It is adopted only
  // when the admin picks its revision on the conflict panel, never by loading an old version.
  const [adoptedId, setAdoptedId] = useState(null);
  const policyId = adoptedId ?? policy?.id;
  const alive = useRef(false);
  const onOpenRef = useRef(onOpen);
  onOpenRef.current = onOpen;
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  const dirty = text !== baseline;
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  function edit(value) {
    setText(value);
    setError(null);
    setNotice('');
  }

  /** The already-exists conflict describes the scope as it was; changing the scope or an id clears it. */
  function clearExists() {
    setConflict((c) => (c?.kind === 'exists' ? null : c));
  }

  function explain(err) {
    if (err.status === 403) return { message: 'You do not have permission to change this policy.' };
    return { message: err.message, field: err.field };
  }

  async function handleConflict(fromDelete = false) {
    setConflict({ kind: 'checking' });
    queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'policies'] });
    try {
      const latest = await findPolicyByScope(policy.scope_key);
      setConflict(latest
        ? { kind: 'stale', id: latest.id, revision: latest.revision, document: latest.document, fromDelete }
        : { kind: 'deleted' });
    } catch {
      // Keep fromDelete, so the "Not deleted" text and Try again both survive a failed reload.
      setConflict({ kind: 'unknown', fromDelete });
    }
  }

  async function save(expectedOverride) {
    const parsed = parseDocument(text);
    if (parsed.error) {
      setError({ message: parsed.error });
      return;
    }
    const body = { scope_type: isNew ? scopeType : policy.scope_type, document: parsed.value };
    if (isNew) {
      const errors = {};
      if (isAdmin && scopeType !== 'global' && !isId(orgInput)) errors.org = 'Organization ID must contain digits only, such as 12.';
      if (scopeType === 'team' && !isId(teamInput)) errors.team = 'Team ID must contain digits only, such as 4.';
      setIdErrors(errors);
      if (Object.keys(errors).length > 0) return;
      if (isAdmin && scopeType !== 'global') body.organization_id = Number(orgInput);
      if (scopeType === 'team') body.team_id = Number(teamInput);
      body.expected_revision = 0;
    } else {
      if (policy.organization_id != null) body.organization_id = policy.organization_id;
      if (policy.team_id != null) body.team_id = policy.team_id;
      body.expected_revision = expectedOverride ?? baseRevision;
    }
    setBusy(true);
    setError(null);
    try {
      const response = await savePolicy(body);
      setBaseline(text);
      setBaseRevision(response.data.revision);
      setConflict(null);
      setNotice(`Saved as revision ${response.data.revision}.`);
      queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'policies'] });
      queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'revisions'] });
      onSaved?.(response.data);
    } catch (err) {
      if (err.status === 409 && isNew) {
        setConflict({ kind: 'exists', scopeKey: scopeKeyFor(scopeType, isAdmin ? orgInput : ownOrgId, teamInput) });
      } else if (err.status === 409) {
        await handleConflict();
      } else {
        setError(explain(err));
      }
    } finally {
      setBusy(false);
    }
  }

  /**
   * Open the policy that already holds this scope. The draft stays until the user confirms the switch.
   * If the admin has moved on (this editor is unmounted) the reply is ignored.
   */
  async function openExisting() {
    setBusy(true);
    try {
      const found = await findPolicyByScope(conflict.scopeKey);
      if (!alive.current) return;
      if (found) {
        setPendingVersion(null);
        setConfirmDelete(false);
        onOpenRef.current?.(found);
      } else {
        setConflict(null);
        setError({ message: 'That policy no longer exists. Save again to create it.' });
      }
    } catch {
      if (alive.current) setError({ message: 'Could not open the existing policy. Try again.' });
    } finally {
      if (alive.current) setBusy(false);
    }
  }

  /** Load a history version into the draft. It stays an unsaved change until the user saves. */
  function loadVersion(document) {
    setText(prettyJson(document));
    setError(null);
    setNotice('');
  }

  function chooseVersion(document) {
    if (dirty) {
      setPendingVersion({ document });
      return;
    }
    loadVersion(document);
  }

  /**
   * Adopt the latest saved revision after a conflict: its document, revision and id become the base for
   * saving and deleting. The recreated policy keeps its own history.
   */
  function adoptLatest(latest) {
    const value = prettyJson(latest.document);
    setConflict(null);
    setText(value);
    setBaseline(value);
    setBaseRevision(latest.revision);
    if (latest.id != null) setAdoptedId(latest.id);
    setError(null);
  }

  async function confirmDeletion() {
    setBusy(true);
    setDeleteError('');
    try {
      await deletePolicy(policyId, baseRevision);
      setConfirmDelete(false);
      queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'policies'] });
      onDeleted?.();
    } catch (err) {
      if (err.status === 409 || err.status === 404) {
        // Changed or removed meanwhile: close the prompt, then load what is saved now (the draft is kept).
        setConfirmDelete(false);
        await handleConflict(true);
      } else {
        setDeleteError(errorText(explain(err)));
      }
    } finally {
      setBusy(false);
    }
  }

  const docId = `${ids}-doc`;
  const busyConflict = busy || conflict?.kind === 'checking';

  return (
    <section aria-label="Edit policy" className="ai-card">
      <h3 className="ai-section-title">{isNew ? 'New policy' : `Policy ${policy.scope_key}`}</h3>

      {isNew ? (
        <div className="form-grid">
          <div className="form-group">
            <label htmlFor={`${ids}-scope`}>Scope</label>
            <select id={`${ids}-scope`} value={scopeType} onChange={(e) => { setScopeType(e.target.value); clearExists(); }}>
              {isAdmin ? <option value="global">global</option> : null}
              <option value="org">organization</option>
              <option value="team">team</option>
            </select>
          </div>
          {isAdmin && scopeType !== 'global' ? (
            <div className="form-group">
              <label htmlFor={`${ids}-org`}>Organization ID</label>
              <input
                id={`${ids}-org`}
                value={orgInput}
                onChange={(e) => { setOrgInput(e.target.value); setIdErrors({ ...idErrors, org: undefined }); clearExists(); }}
                inputMode="numeric"
                aria-invalid={idErrors.org ? 'true' : undefined}
              />
              {idErrors.org ? <p role="alert" className="alert-error">{idErrors.org}</p> : null}
            </div>
          ) : null}
          {scopeType === 'team' ? (
            <div className="form-group">
              <label htmlFor={`${ids}-team`}>Team ID</label>
              <input
                id={`${ids}-team`}
                value={teamInput}
                onChange={(e) => { setTeamInput(e.target.value); setIdErrors({ ...idErrors, team: undefined }); clearExists(); }}
                inputMode="numeric"
                aria-invalid={idErrors.team ? 'true' : undefined}
              />
              {idErrors.team ? <p role="alert" className="alert-error">{idErrors.team}</p> : null}
            </div>
          ) : null}
        </div>
      ) : null}

      <div className="form-group">
        <label htmlFor={docId}>Policy document (JSON)</label>
        <textarea
          id={docId}
          className="ai-editor"
          rows={14}
          spellCheck={false}
          value={text}
          readOnly={readOnly}
          onChange={(e) => edit(e.target.value)}
        />
      </div>
      <p className="ai-help">
        An endpoint with no programs listed allows ANY program to reach it. A lower scope can only tighten what a higher scope allows.
      </p>
      {readOnly ? <p className="ai-help">Only a platform admin can edit the global policy.</p> : null}

      {error ? (
        <p role="alert" className="alert-error ai-wrap">
          {error.message}
          {error.field ? ` Field: ${error.field}` : ''}
        </p>
      ) : null}
      {notice ? <p role="status" className="alert-success">{notice}</p> : null}

      {conflict?.kind === 'checking' ? <p role="status">Checking the latest saved revision...</p> : null}

      {conflict?.kind === 'stale' ? (
        <div role="alert" className="ai-conflict">
          <p>
            {conflict.fromDelete ? 'Not deleted. ' : null}
            Someone saved this policy while you were editing. The latest saved revision is {conflict.revision}.
            Your draft is kept above. Choose which version to keep.
          </p>
          <pre aria-label="Latest saved document" className="ai-pre">{prettyJson(conflict.document)}</pre>
          <div className="form-actions">
            {dirty ? (
              <button
                type="button"
                className="btn-primary"
                disabled={busy}
                onClick={() => {
                  if (conflict.id != null) setAdoptedId(conflict.id);
                  save(conflict.revision);
                }}
              >
                Save my draft over revision {conflict.revision}
              </button>
            ) : null}
            <button type="button" className="btn-secondary" disabled={busy} onClick={() => adoptLatest(conflict)}>
              Discard my draft and use revision {conflict.revision}
            </button>
          </div>
        </div>
      ) : null}

      {conflict?.kind === 'unknown' ? (
        <div role="alert" className="ai-conflict">
          <p>
            {conflict.fromDelete ? 'Not deleted. ' : null}
            Could not load the latest revision. Your draft is kept. Try again before saving.
          </p>
          <div className="form-actions">
            <button type="button" className="btn-secondary" onClick={() => handleConflict(conflict.fromDelete)}>
              Try again
            </button>
          </div>
        </div>
      ) : null}

      {conflict?.kind === 'deleted' ? (
        <div role="alert" className="ai-conflict">
          <p>This policy was deleted while you were editing. Your draft is kept above.</p>
          <div className="form-actions">
            <button type="button" className="btn-primary" disabled={busy} onClick={() => save(0)}>
              Recreate the policy from my draft
            </button>
          </div>
        </div>
      ) : null}

      {conflict?.kind === 'exists' ? (
        <div role="alert" className="ai-conflict">
          <p className="ai-wrap">
            A policy for {conflict.scopeKey} already exists. Your draft is kept above. Open the existing policy to edit it instead.
          </p>
          <div className="form-actions">
            <button type="button" className="btn-secondary" disabled={busy} onClick={openExisting}>
              Open the existing policy
            </button>
          </div>
        </div>
      ) : null}

      {!readOnly && (!conflict || conflict.kind === 'deleted') ? (
        <div className="form-actions">
          {conflict ? null : (
            <button type="button" className="btn-primary" disabled={busyConflict} onClick={() => save()}>Save policy</button>
          )}
          {!isNew && !conflict ? (
            <button type="button" className="btn-danger" disabled={busy} onClick={() => setConfirmDelete(true)}>
              Delete policy
            </button>
          ) : null}
        </div>
      ) : null}

      {!isNew ? <PolicyRevisions policyId={policyId} onUse={chooseVersion} /> : null}

      {confirmDelete ? (
        <ConfirmDialog
          title="Delete policy?"
          confirmLabel="Delete policy"
          busy={busy}
          error={deleteError}
          onConfirm={confirmDeletion}
          onCancel={() => setConfirmDelete(false)}
        >
          <p>{policy.scope_key} will stop applying to endpoints. Its history is kept.</p>
          {dirty ? <p>Your unsaved draft will be lost too.</p> : null}
        </ConfirmDialog>
      ) : null}

      {pendingVersion ? (
        <ConfirmDialog
          title="Replace your draft?"
          confirmLabel="Replace draft"
          cancelLabel="Keep my draft"
          onConfirm={() => {
            const { document } = pendingVersion;
            setPendingVersion(null);
            loadVersion(document);
          }}
          onCancel={() => setPendingVersion(null)}
        >
          <p>Your draft has changes that have not been saved. Loading this version replaces them.</p>
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
