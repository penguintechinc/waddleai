import { useEffect, useRef, useState } from 'react';
import { createEnrollmentToken } from '../../api/aiSandbox';
import Dialog from './Dialog';
import { errorText, isId } from './format';

const HOUR_CHOICES = [1, 24, 72, 168];
const SERVER_FIELDS = ['label', 'expires_in_hours', 'organization_id', 'team_id'];

/**
 * Creates an enrollment token and shows it once. The token lives only in this component's state:
 * it is never stored in a query cache, the URL, web storage or a log line.
 * ``sendOrganization`` is true for a platform admin, who names the organisation (defaulting to their
 * own). Others get their own organisation server-side. A team is optional; without one no team policy
 * applies to the machine, and a team cannot be assigned later.
 */
export default function EnrollmentDialog({ organizationId, sendOrganization, onClose }) {
  const [label, setLabel] = useState('');
  const [hours, setHours] = useState(24);
  const [orgInput, setOrgInput] = useState(organizationId != null ? String(organizationId) : '');
  const [teamInput, setTeamInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [fieldErrors, setFieldErrors] = useState({});
  const [token, setToken] = useState('');
  const [copyNote, setCopyNote] = useState('');
  const tokenInput = useRef(null);

  const shownOrg = sendOrganization ? orgInput.trim() : organizationId;
  const orgLine = shownOrg
    ? `Machines that enroll with this token join organization ${shownOrg}.`
    : 'Machines that enroll with this token join your organization.';

  useEffect(() => {
    if (token) {
      tokenInput.current?.focus();
      tokenInput.current?.select();
    }
  }, [token]);

  function validate() {
    const errors = {};
    if (!label.trim()) errors.label = 'Enter a label for this token.';
    if (sendOrganization && !isId(orgInput)) {
      errors.organization_id = 'Organization ID must contain digits only, such as 12.';
    }
    if (teamInput.trim() && !isId(teamInput)) {
      errors.team_id = 'Team ID must contain digits only, such as 4. Leave it empty for no team.';
    }
    return errors;
  }

  /**
   * The server answers 404 for an unknown or foreign id alike, so the message names the field that was
   * sent. With both an organisation and a team sent, either may be the wrong one, so both fields say so.
   */
  function notFoundErrors() {
    const teamSent = teamInput.trim() !== '';
    if (sendOrganization && teamSent) {
      const both = 'Either the organization or the team was not found. Check both IDs.';
      return { organization_id: both, team_id: both };
    }
    if (sendOrganization) return { organization_id: 'No such organization.' };
    return { team_id: 'No such team in this organization.' };
  }

  async function create(event) {
    event.preventDefault();
    const errors = validate();
    setFieldErrors(errors);
    setError('');
    if (Object.keys(errors).length > 0) return;
    setBusy(true);
    try {
      const created = await createEnrollmentToken({
        label: label.trim(),
        expires_in_hours: Number(hours),
        ...(sendOrganization ? { organization_id: Number(orgInput) } : {}),
        ...(teamInput.trim() ? { team_id: Number(teamInput) } : {}),
      });
      setToken(created.token);
    } catch (err) {
      if (err.status === 404 && (sendOrganization || teamInput.trim())) setFieldErrors(notFoundErrors());
      else if (SERVER_FIELDS.includes(err.field)) setFieldErrors({ [err.field]: err.message });
      else setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  async function copy() {
    try {
      await navigator.clipboard.writeText(token);
      setCopyNote('Copied to the clipboard.');
    } catch {
      tokenInput.current?.select();
      setCopyNote('Could not copy automatically. The token is selected; copy it manually.');
    }
  }

  return (
    <Dialog title="Create enrollment token" onClose={onClose} busy={busy}>
      {token ? (
        <div className="ai-dialog-body">
          <p>{orgLine}</p>
          <p>Copy this token now. It is shown only once and cannot be displayed again.</p>
          <label htmlFor="ai-enroll-token">Enrollment token</label>
          <input
            id="ai-enroll-token"
            ref={tokenInput}
            readOnly
            value={token}
            className="ai-token"
            onFocus={(e) => e.target.select()}
          />
          <div className="form-actions">
            <button type="button" className="btn-secondary" onClick={copy}>Copy token</button>
          </div>
          {copyNote ? <p role="status">{copyNote}</p> : null}
          <div className="form-actions">
            <button type="button" className="btn-primary" onClick={onClose}>Close</button>
          </div>
        </div>
      ) : (
        <form className="ai-dialog-body" onSubmit={create}>
          <p>{orgLine}</p>
          <p>
            Without a team, no team policy applies to this machine. A team cannot be assigned later.
          </p>
          <div className="form-group">
            <label htmlFor="ai-enroll-label">Label (required)</label>
            <input
              id="ai-enroll-label"
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              maxLength={120}
              required
              aria-required="true"
            />
            {fieldErrors.label ? <p role="alert" className="alert-error">{fieldErrors.label}</p> : null}
          </div>
          {sendOrganization ? (
            <div className="form-group">
              <label htmlFor="ai-enroll-org">Organization ID (required)</label>
              <input
                id="ai-enroll-org"
                inputMode="numeric"
                value={orgInput}
                onChange={(e) => setOrgInput(e.target.value)}
                aria-required="true"
              />
              {fieldErrors.organization_id ? (
                <p role="alert" className="alert-error">{fieldErrors.organization_id}</p>
              ) : null}
            </div>
          ) : null}
          <div className="form-group">
            <label htmlFor="ai-enroll-team">Team ID (optional)</label>
            <input
              id="ai-enroll-team"
              inputMode="numeric"
              value={teamInput}
              onChange={(e) => setTeamInput(e.target.value)}
              placeholder="No team"
            />
            {fieldErrors.team_id ? <p role="alert" className="alert-error">{fieldErrors.team_id}</p> : null}
          </div>
          <div className="form-group">
            <label htmlFor="ai-enroll-hours">Expires in hours</label>
            <select id="ai-enroll-hours" value={hours} onChange={(e) => setHours(e.target.value)}>
              {HOUR_CHOICES.map((h) => (
                <option key={h} value={h}>{h}</option>
              ))}
            </select>
            {fieldErrors.expires_in_hours ? (
              <p role="alert" className="alert-error">{fieldErrors.expires_in_hours}</p>
            ) : null}
          </div>
          {error ? <p role="alert" className="alert-error">{error}</p> : null}
          <div className="form-actions">
            <button type="button" className="btn-secondary" onClick={onClose} disabled={busy}>Cancel</button>
            <button type="submit" className="btn-primary" disabled={busy}>Create token</button>
          </div>
        </form>
      )}
    </Dialog>
  );
}
