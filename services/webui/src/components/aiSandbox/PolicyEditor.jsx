import { useEffect, useId, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { deletePolicy, findPolicyByScope, savePolicy } from '../../api/aiSandbox';
import ConfirmDialog from './ConfirmDialog';
import PolicyRevisions from './PolicyRevisions';
import { parseDocument, prettyJson } from './format';

const DEFAULT_DOCUMENT = { version: 1 };

const toInt = (value) => {
  const n = Number.parseInt(value, 10);
  return Number.isNaN(n) ? undefined : n;
};

/** Editor for one policy, or for a new one when ``policy`` is null. Holds the draft in state only. */
export default function PolicyEditor({ policy, isAdmin, onDirtyChange, onSaved, onDeleted }) {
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
  const [error, setError] = useState(null);
  const [notice, setNotice] = useState('');
  const [conflict, setConflict] = useState(null);
  const [baseRevision, setBaseRevision] = useState(policy?.revision);
  const [busy, setBusy] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleteError, setDeleteError] = useState('');

  const dirty = text !== baseline;
  useEffect(() => {
    onDirtyChange?.(dirty);
  }, [dirty, onDirtyChange]);

  function edit(value) {
    setText(value);
    setError(null);
    setNotice('');
  }

  function explain(err) {
    if (err.status === 403) return { message: 'You do not have permission to change this policy.' };
    return { message: err.message, field: err.field };
  }

  async function handleConflict() {
    queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'policies'] });
    try {
      const latest = await findPolicyByScope(policy.scope_key);
      setConflict(latest ? { revision: latest.revision, document: latest.document } : { revision: null, document: null });
    } catch {
      setConflict({ revision: null, document: null });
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
      if (isAdmin && scopeType !== 'global') body.organization_id = toInt(orgInput);
      if (scopeType === 'team') body.team_id = toInt(teamInput);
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
      if (err.status === 409 && !isNew) {
        await handleConflict();
      } else {
        setError(explain(err));
      }
    } finally {
      setBusy(false);
    }
  }

  /** Load a history version into the draft. It stays an unsaved change until the user saves. */
  function loadVersion(document) {
    setText(prettyJson(document));
    setError(null);
    setNotice('');
  }

  /** Adopt the latest saved revision after a conflict; it becomes the new base for saving. */
  function adoptLatest(latest) {
    const value = prettyJson(latest.document);
    setConflict(null);
    setText(value);
    setBaseline(value);
    setBaseRevision(latest.revision);
    setError(null);
  }

  async function confirmDeletion() {
    setBusy(true);
    setDeleteError('');
    try {
      await deletePolicy(policy.id);
      setConfirmDelete(false);
      queryClient.invalidateQueries({ queryKey: ['ai-sandbox', 'policies'] });
      onDeleted?.();
    } catch (err) {
      setDeleteError(explain(err).message);
    } finally {
      setBusy(false);
    }
  }

  const docId = `${ids}-doc`;

  return (
    <section aria-label="Edit policy" className="ai-card">
      <h3 className="ai-section-title">{isNew ? 'New policy' : `Policy ${policy.scope_key}`}</h3>

      {isNew ? (
        <div className="form-grid">
          <div className="form-group">
            <label htmlFor={`${ids}-scope`}>Scope</label>
            <select id={`${ids}-scope`} value={scopeType} onChange={(e) => setScopeType(e.target.value)}>
              {isAdmin ? <option value="global">global</option> : null}
              <option value="org">organization</option>
              <option value="team">team</option>
            </select>
          </div>
          {isAdmin && scopeType !== 'global' ? (
            <div className="form-group">
              <label htmlFor={`${ids}-org`}>Organization ID</label>
              <input id={`${ids}-org`} value={orgInput} onChange={(e) => setOrgInput(e.target.value)} inputMode="numeric" />
            </div>
          ) : null}
          {scopeType === 'team' ? (
            <div className="form-group">
              <label htmlFor={`${ids}-team`}>Team ID</label>
              <input id={`${ids}-team`} value={teamInput} onChange={(e) => setTeamInput(e.target.value)} inputMode="numeric" />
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
        <p role="alert" className="alert-error">
          {error.message}
          {error.field ? ` Field: ${error.field}` : ''}
        </p>
      ) : null}
      {notice ? <p role="status" className="alert-success">{notice}</p> : null}

      {conflict ? (
        <div role="alert" className="ai-conflict">
          {conflict.revision != null ? (
            <p>
              Someone saved this policy while you were editing. The latest saved revision is {conflict.revision}.
              Your draft is kept above. Choose which version to keep.
            </p>
          ) : (
            <p>Could not load the latest revision. Reload the page before saving.</p>
          )}
          {conflict.document ? (
            <pre aria-label="Latest saved document" className="ai-pre">{prettyJson(conflict.document)}</pre>
          ) : null}
          {conflict.revision != null ? (
            <div className="form-actions">
              <button type="button" className="btn-primary" disabled={busy} onClick={() => save(conflict.revision)}>
                Save my draft as revision {conflict.revision}
              </button>
              {conflict.document ? (
                <button type="button" className="btn-secondary" disabled={busy} onClick={() => adoptLatest(conflict)}>
                  Discard my draft and use revision {conflict.revision}
                </button>
              ) : null}
            </div>
          ) : null}
        </div>
      ) : null}

      {!readOnly && !conflict ? (
        <div className="form-actions">
          <button type="button" className="btn-primary" disabled={busy} onClick={() => save()}>Save policy</button>
          {!isNew ? (
            <button type="button" className="btn-danger" disabled={busy} onClick={() => setConfirmDelete(true)}>
              Delete policy
            </button>
          ) : null}
        </div>
      ) : null}

      {!isNew ? <PolicyRevisions policyId={policy.id} onUse={loadVersion} /> : null}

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
        </ConfirmDialog>
      ) : null}
    </section>
  );
}
