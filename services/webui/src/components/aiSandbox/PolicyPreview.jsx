import { useEffect, useRef, useState } from 'react';
import { getEffectivePolicy } from '../../api/aiSandbox';
import { errorText, isId, prettyJson } from './format';

/**
 * Shows the merged policy an endpoint gets. The result is labelled with the scope it was asked for,
 * and it is cleared when an input changes or when ``version`` moves (a policy was saved or deleted).
 * Replies to an older request are ignored.
 */
export default function PolicyPreview({ isAdmin, version }) {
  const [orgId, setOrgId] = useState('');
  const [teamId, setTeamId] = useState('');
  const [result, setResult] = useState(null);
  const [error, setError] = useState(null);
  const [fieldErrors, setFieldErrors] = useState({});
  const latest = useRef(0);

  function invalidate() {
    latest.current += 1;
    setResult(null);
    setError(null);
  }

  useEffect(() => {
    invalidate();
  }, [version]);

  function changeOrg(value) {
    setOrgId(value);
    setFieldErrors((f) => ({ ...f, org: undefined }));
    invalidate();
  }

  function changeTeam(value) {
    setTeamId(value);
    setFieldErrors((f) => ({ ...f, team: undefined }));
    invalidate();
  }

  async function preview() {
    const org = isAdmin ? orgId.trim() : '';
    const team = teamId.trim();
    const errors = {};
    if (isAdmin && !org) errors.org = 'Enter an organization ID to preview.';
    else if (isAdmin && !isId(org)) errors.org = 'Organization ID must contain digits only, such as 12.';
    if (team && !isId(team)) errors.team = 'Team ID must contain digits only, such as 4.';
    setFieldErrors(errors);
    if (Object.keys(errors).length > 0) {
      invalidate();
      return;
    }
    // "01" and "1" name the same organisation; the API and the label both use the normalised id.
    const orgNumber = isAdmin ? String(Number(org)) : null;
    const ticket = latest.current + 1;
    latest.current = ticket;
    setError(null);
    try {
      const data = await getEffectivePolicy({
        organization_id: orgNumber ?? undefined,
        team_id: team || undefined,
      });
      if (ticket !== latest.current) return;
      setResult({ ...data, org: orgNumber, team: team || null });
    } catch (err) {
      if (ticket !== latest.current) return;
      setResult(null);
      setError(err);
    }
  }

  const unset = result?.unset_fields ?? [];
  const scope = result
    ? `${result.org ? `organization ${result.org}` : 'your organization'}${result.team ? `, team ${result.team}` : ', no team'}`
    : '';

  return (
    <section aria-labelledby="ai-preview-heading" className="ai-card">
      <h3 id="ai-preview-heading" className="ai-section-title">Effective policy preview</h3>
      <div className="form-grid">
        {isAdmin ? (
          <div className="form-group">
            <label htmlFor="ai-preview-org">Preview organization ID</label>
            <input
              id="ai-preview-org"
              value={orgId}
              onChange={(e) => changeOrg(e.target.value)}
              inputMode="numeric"
              aria-invalid={fieldErrors.org ? 'true' : undefined}
              aria-describedby={fieldErrors.org ? 'ai-preview-org-error' : undefined}
            />
            {fieldErrors.org ? <p id="ai-preview-org-error" role="alert" className="alert-error">{fieldErrors.org}</p> : null}
          </div>
        ) : null}
        <div className="form-group">
          <label htmlFor="ai-preview-team">Preview team ID</label>
          <input
            id="ai-preview-team"
            value={teamId}
            onChange={(e) => changeTeam(e.target.value)}
            inputMode="numeric"
            aria-invalid={fieldErrors.team ? 'true' : undefined}
            aria-describedby={fieldErrors.team ? 'ai-preview-team-error' : undefined}
          />
          {fieldErrors.team ? <p id="ai-preview-team-error" role="alert" className="alert-error">{fieldErrors.team}</p> : null}
        </div>
      </div>
      <button type="button" className="btn-secondary" onClick={preview}>Preview effective policy</button>
      {error?.status === 403 ? (
        <p role="alert" className="alert-error">You do not have permission to preview this policy.</p>
      ) : null}
      {error && error.status !== 403 ? <p role="alert" className="alert-error">{errorText(error)}</p> : null}
      {result ? (
        <div>
          <p>Preview for {scope}.</p>
          <p>
            {unset.length > 0
              ? `Not set by the global or organisation policy: ${unset.join(', ')}. A blank field means no limit is set there, not that the endpoint is blocked.`
              : 'Every field is set by the global or organisation policy.'}
          </p>
          <pre className="ai-pre">{prettyJson(result.document)}</pre>
        </div>
      ) : null}
    </section>
  );
}
