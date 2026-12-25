import { useState } from 'react';
import { getEffectivePolicy } from '../../api/aiSandbox';
import { prettyJson } from './format';

/** Shows the merged policy an endpoint gets, and which fields no policy sets. */
export default function PolicyPreview({ isAdmin }) {
  const [orgId, setOrgId] = useState('');
  const [teamId, setTeamId] = useState('');
  const [result, setResult] = useState(null);
  const [error, setError] = useState('');

  async function preview() {
    if (isAdmin && !orgId) {
      setResult(null);
      setError('Enter an organization ID to preview.');
      return;
    }
    setError('');
    try {
      const data = await getEffectivePolicy({
        organization_id: isAdmin ? orgId : undefined,
        team_id: teamId || undefined,
      });
      setResult(data);
    } catch (err) {
      setResult(null);
      setError(err.message);
    }
  }

  const unset = result?.unset_fields ?? [];

  return (
    <section aria-labelledby="ai-preview-heading" className="ai-card">
      <h3 id="ai-preview-heading" className="ai-section-title">Effective policy preview</h3>
      <div className="form-grid">
        {isAdmin ? (
          <div className="form-group">
            <label htmlFor="ai-preview-org">Preview organization ID</label>
            <input id="ai-preview-org" value={orgId} onChange={(e) => setOrgId(e.target.value)} inputMode="numeric" />
          </div>
        ) : null}
        <div className="form-group">
          <label htmlFor="ai-preview-team">Preview team ID</label>
          <input id="ai-preview-team" value={teamId} onChange={(e) => setTeamId(e.target.value)} inputMode="numeric" />
        </div>
      </div>
      <button type="button" className="btn-secondary" onClick={preview}>Preview effective policy</button>
      {error ? <p role="alert" className="alert-error">{error}</p> : null}
      {result ? (
        <div>
          <p>
            {unset.length > 0
              ? `No limit set by any policy: ${unset.join(', ')}`
              : 'Every field is set by at least one policy.'}
          </p>
          <pre className="ai-pre">{prettyJson(result.document)}</pre>
        </div>
      ) : null}
    </section>
  );
}
