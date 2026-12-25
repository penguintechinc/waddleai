import { useRef, useState } from 'react';
import { createEnrollmentToken } from '../../api/aiSandbox';
import Dialog from './Dialog';

const HOUR_CHOICES = [1, 24, 72, 168];

/**
 * Creates an enrollment token and shows it once. The token lives only in this component's state:
 * it is never stored in a query cache, the URL, web storage or a log line.
 */
export default function EnrollmentDialog({ organizationId, onClose }) {
  const [label, setLabel] = useState('');
  const [hours, setHours] = useState(24);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [token, setToken] = useState('');
  const [copyNote, setCopyNote] = useState('');
  const tokenInput = useRef(null);

  async function create(event) {
    event.preventDefault();
    setBusy(true);
    setError('');
    try {
      const created = await createEnrollmentToken({
        label: label.trim(),
        expires_in_hours: Number(hours),
        organization_id: organizationId,
      });
      setToken(created.token);
    } catch (err) {
      setError(err.message);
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
    <Dialog title="Create enrollment token" onClose={onClose}>
      {token ? (
        <div className="ai-dialog-body">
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
          <div className="form-group">
            <label htmlFor="ai-enroll-label">Label</label>
            <input id="ai-enroll-label" value={label} onChange={(e) => setLabel(e.target.value)} maxLength={120} />
          </div>
          <div className="form-group">
            <label htmlFor="ai-enroll-hours">Expires in hours</label>
            <select id="ai-enroll-hours" value={hours} onChange={(e) => setHours(e.target.value)}>
              {HOUR_CHOICES.map((h) => (
                <option key={h} value={h}>{h}</option>
              ))}
            </select>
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
